"""The metering outbox: one economic effect, owed in Postgres, landed in Redis exactly once.

**The two stores have to agree, and only one of them is durable.** Redis holds the live
balances a request is checked against (§18.4) and Postgres is their mirror (§4.4). Before
this module the Redis write happened *inside* the caller's transaction, which meant the
two writes were ordered the wrong way round for durability: the part that could roll back
was the part that had already been spent. A refunded payment that clawed back credits and
then failed its own transaction left the clawback live with its guard gone, so the next
delivery of the same refund clawed back again; a grant could outlive the purchase that
authorised it; and a settle's mirror could push an uncommitted balance into the durable
record.

**The fix is the shape §23.3 already asks for on the other side of the house.** A Track A
outbox event is written in the same transaction as the change that caused it. This is the
same rule for money: the *intent* — a `balance_movements` row named for the operation —
commits with the write that authorises it, and only after that commit does anything touch
Redis. A rollback then takes the effect away with its cause instead of leaving it behind.

**`op_id` is the operation's name, and it is the whole idempotency story.**
`grant:{checkout_session}`, `refund:{payment_intent}:{target}`, `settle:{reservation}` —
the identity of the *fact*, not of the attempt to record it. A redelivered Stripe event
reaches the same row and no-ops; a second row for the same fact is not merely unlikely,
it is impossible. The Redis script writes a marker under the same name in the same atomic
step as the amount, so "already landed" and "already recorded" are two halves of one
guard: the row cannot see a move that landed after its transaction rolled back, and the
marker cannot survive a flush.

**Applying is at-least-once and re-entrant by construction.** A crash between the commit
and the callback leaves a `pending` row; the sweeper finds it. A crash between the Redis
write and this module's own commit leaves both a `pending` row *and* a marker, and the
replay reads the state back and writes the mirror level rather than moving the amount
again. Neither path can double-spend, so nothing here needs a lock manager, a two-phase
commit, or a human.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine, Capacities, write_back
from eulen.accounts.entitlements import capacities_for, effective_tier
from eulen.accounts.metering import BalanceMovement, MovementState, Pool
from eulen.accounts.subscriptions import resolve
from eulen.data.engine import Database, queue_after_commit

logger = logging.getLogger(__name__)

SWEEP_BATCH: int = 200
"""How many stranded movements one sweep picks up.

A bound rather than "everything pending", so a long outage cannot turn one sweep into an
unbounded transaction against a table that has been accumulating for as long as the outage
lasted. Anything past the batch is simply the next sweep's problem, five minutes later
(`eulen.accounts.jobs`)."""


class Movements:
    """Records economic effects, and is the only thing that lands them on the live balances.

    Holds the process-wide collaborators it applies through — the database, the bucket
    engine, and the settings the current tier's capacities are read from — and no
    per-account state. Built once, inside the metering service that owns every effect this
    backend makes, and reached from there (`CreditService.movements`) by the callers that
    record an effect without charging for work: the billing layer's grants and clawbacks.
    """

    def __init__(self, database: Database, engine: BucketEngine, settings: AppSettings) -> None:
        self._database = database
        self._engine = engine
        self._settings = settings

    async def queue(
        self,
        session: AsyncSession,
        *,
        op_id: str,
        user_id: uuid.UUID,
        pool: Pool | None,
        amount: Decimal,
        from_overage: bool,
        at: datetime,
        capacities: Capacities | None = None,
        reference: str | None = None,
    ) -> bool:
        """Record that `amount` must land on `user_id`'s `pool`, in this transaction.

        The row and the write that authorises it commit together or not at all — that is
        the entire durability property, and it is why this takes the caller's session
        rather than opening one of its own. Returns whether this call was the one that
        recorded the fact; a duplicate reaches the same `op_id` and loses the insert.

        `capacities` is the plan the effect was authorised under, and it is recorded so the
        apply lands the amount in the same unit the spend that placed it used. Omitted only
        by a caller with no plan to name — the billing layer's effects, which move the
        overage ledger and touch no window.

        The apply is registered either way. A conflicting insert means the fact was
        already recorded, which on a redelivery is normally "already applied too" — but on
        a row left `pending` by a crash it means "still owed", and picking that up here is
        what makes a redelivery of an old event self-healing rather than a job for the
        sweeper alone.

        **Zero is a real amount.** A settle whose work cost exactly what it held returns
        nothing and still has a mirror to bring level.
        """
        recorded = True
        try:
            async with session.begin_nested():
                session.add(
                    BalanceMovement(
                        op_id=op_id,
                        user_id=user_id,
                        pool=pool,
                        amount=amount,
                        from_overage=from_overage,
                        capacity_5h=None if capacities is None else capacities.five_hour,
                        capacity_5d=None if capacities is None else capacities.five_day,
                        state=MovementState.PENDING,
                        reference=reference,
                        effective_at=at,
                    )
                )
        except IntegrityError:
            recorded = False
            logger.info(
                "A movement with this operation name is already recorded",
                extra={"op_id": op_id, "user_id": str(user_id)},
            )

        async def land() -> None:
            await self.apply(op_id)

        queue_after_commit(session, land)
        return recorded

    async def apply(self, op_id: str) -> bool:
        """Land one recorded effect on the live balances and the mirror, exactly once.

        Own transaction, taken outside any caller's: the effect must not reach Redis
        before the row authorising it is committed, which is the ordering the whole module
        exists to enforce. Returns whether this call was the one that brought the movement
        to `applied`.

        Idempotent under a crash at either of the two writes. If the row is already
        `applied`, there is nothing to do. If the operation's marker is already in Redis,
        the amount is not applied a second time — the script answers with the state the
        first attempt left behind and this writes the mirror to match, which is all a
        replay is ever for.
        """
        async with self._database.session() as session:
            movement = await _locked_movement(session, op_id)
            if movement is None or movement.state is MovementState.APPLIED:
                return False

            # The capacities are the ones the effect was authorised under, not the plan the
            # account happens to be on when the apply runs. A hold's return inverses the
            # spend that placed it, so it has to be arithmetic in the same unit: under a
            # smaller plan read off the account now, the return would be clamped and the
            # reserve-then-settle round trip would stop netting to the action's charge.
            # The write-back below carries them onto the mirror rows with the balance, so
            # the ledger is re-denominated by the first effect queued after a plan change.
            subscription = await resolve(session, movement.user_id)
            # An effect on the overage ledger records no pool, because purchased credits are
            # one balance per account and not per pool (§18.7). The script still names the
            # two window keys it does not touch on that path, so the account's general pair
            # stands in as an argument it ignores: the write-back below covers only the
            # ledger `from_overage` names, and the window rows the ensure may create are the
            # ones this account's first spend would create anyway, at the tier's real
            # capacities. `movement.pool` itself stays null.
            pool = movement.pool if movement.pool is not None else Pool.GENERAL
            capacities = _recorded_capacities(movement)
            if capacities is None:
                # An effect that names no plan — the billing layer's grants, refunds and
                # disputes. It moves the overage ledger and neither window, so the capacities
                # only have to be well-defined, not exact.
                capacities = capacities_for(self._settings, effective_tier(subscription), pool)
            rows = await self._engine.lock_mirror(
                session,
                movement.user_id,
                pool=pool,
                capacities=capacities,
                now=movement.effective_at,
            )
            result = await self._engine.adjust(
                session,
                movement.user_id,
                pool=pool,
                amount=movement.amount,
                capacities=capacities,
                to_overage=movement.from_overage,
                now=movement.effective_at,
                op_id=movement.op_id,
            )
            write_back(
                rows,
                to_overage=movement.from_overage,
                state=result.state,
                overage=result.overage,
                capacities=capacities,
            )
            movement.state = MovementState.APPLIED
            movement.applied_at = datetime.now(UTC)
            await session.flush()
            if result.already_applied:
                logger.info(
                    "A movement's effect had already landed; the mirror was brought level",
                    extra={"op_id": op_id, "user_id": str(movement.user_id)},
                )
            return True

    async def sweep(self, now: datetime) -> int:
        """Apply whatever is still owed, oldest first, and report how much was picked up.

        The backstop for every path that could not run its own callback: a process killed
        between a commit and its after-commit work, a failed apply, a row written by a
        release that did not yet know how to apply it. Bounded per run by `SWEEP_BATCH`,
        so a deep backlog is drained over successive sweeps rather than in one transaction
        that holds its locks for as long as the backlog is deep.

        `now` is the sweep's own clock and is deliberately not the instant any effect is
        as-of: each movement carries its own `effective_at`, and a movement applied late
        must not look like it landed late (§18.4).
        """
        async with self._database.session() as session:
            found = await session.execute(
                select(BalanceMovement.op_id)
                .where(BalanceMovement.state == MovementState.PENDING)
                .order_by(BalanceMovement.created_at, BalanceMovement.op_id)
                .limit(SWEEP_BATCH)
            )
            pending = list(found.scalars().all())
        if not pending:
            return 0

        applied = 0
        for op_id in pending:
            try:
                if await self.apply(op_id):
                    applied += 1
            except Exception:
                # Left `pending` on purpose. The row is durable, the next sweep retries it,
                # and swallowing the error to keep the loop moving would turn a stuck
                # effect into a silent one.
                logger.exception(
                    "A movement could not be applied; it stays pending",
                    extra={"op_id": op_id},
                )
        logger.info(
            "Movement sweep finished",
            extra={"pending": len(pending), "applied": applied, "at": now.isoformat()},
        )
        return applied


def _recorded_capacities(movement: BalanceMovement) -> Capacities | None:
    """The denomination the effect was authorised under, or None where it named no plan.

    Both columns are written together or neither is (`queue`), so a half-recorded pair is
    not a state this can be asked about.
    """
    if movement.capacity_5h is None or movement.capacity_5d is None:
        return None
    return Capacities(five_hour=movement.capacity_5h, five_day=movement.capacity_5d)


async def _locked_movement(session: AsyncSession, op_id: str) -> BalanceMovement | None:
    """The movement row, locked for the length of the apply.

    Locked rather than read, because the apply's own commit is what makes it `applied`, and
    two applies of one `op_id` racing each other would each see `pending` and each write a
    mirror. The loser blocks here until the winner commits and then finds the row already
    terminal.
    """

    found = await session.execute(
        select(BalanceMovement).where(BalanceMovement.op_id == op_id).with_for_update()
    )
    return found.scalars().first()
