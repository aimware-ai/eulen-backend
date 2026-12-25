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

**An asked-for effect records its intent one beat earlier than an owed one.** A grant's
authorising write and its intent are one statement; an admission's are not, because the
answer the bucket gives is what the caller needs *before* the work begins, and that answer
cannot be taken before the intent is durable. So `CreditService.reserve` commits the
reservation row and the hold's movement first and lands the hold immediately after, in its
own call rather than from an after-commit callback, because it has to read the answer. A
crash in between leaves both rows `pending` and the sweeper lands the hold exactly as the
caller would have (`MovementKind`).

**An action can close before the credits asked for it land**: its caller gave up, or its
work ended first. Nothing will settle them then, and the row cannot say whether an earlier
attempt already took them. So the landing asks for them as it always does, which takes them
once, and owes them back under a name of their own (`return:{op_id}`) in the transaction that
ends the movement. Only one landing finds the row `pending` under its lock, so the return is
owed once too.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import literal, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import ledger
from eulen.accounts.buckets import (
    BucketEngine,
    Capacities,
    MirrorRows,
    Outcome,
    SpendResult,
    SpendSource,
    write_back,
)
from eulen.accounts.entitlements import capacities_for, effective_tier
from eulen.accounts.metering import (
    BalanceMovement,
    LedgerStatus,
    MovementKind,
    MovementState,
    Pool,
)
from eulen.accounts.subscriptions import resolve
from eulen.data.engine import Database, queue_after_commit

logger = logging.getLogger(__name__)

SWEEP_BATCH: int = 200
"""How many stranded movements the sweep reads at a time, so that a long outage's backlog is
never held in memory at once."""


@dataclass(frozen=True, slots=True)
class Landing:
    """What one application of a recorded effect found, and what it left behind."""

    state: MovementState
    """The movement's state once this call returns. Always terminal — an application either
    brings the effect to rest or raises and leaves the row for the sweeper."""

    applied: bool
    """Whether *this* call was the one that moved it, as opposed to finding it already
    terminal. What the sweeper counts and what `apply` reports."""

    spend: SpendResult | None
    """The bucket's answer, for the kinds whose landing takes a decision (§18.5).

    `None` for an owed effect, which asks the bucket nothing, and for a call that found the
    movement terminal — that answer was taken by whichever call landed it first, and taking
    it again is exactly what the marker exists to prevent. A caller that needs it after
    losing that race reads the ledger row instead, which is where the answer was written."""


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
        from_overage: bool | None,
        at: datetime,
        kind: MovementKind = MovementKind.ADJUST,
        capacities: Capacities | None = None,
        reservation_id: uuid.UUID | None = None,
        reference: str | None = None,
        apply_after_commit: bool = True,
    ) -> bool:
        """Record that `amount` must land on `user_id`'s `pool`, in this transaction.

        The row and the write that authorises it commit together or not at all — that is
        the entire durability property, and it is why this takes the caller's session
        rather than opening one of its own. Returns whether this call was the one that
        recorded the fact; a duplicate reaches the same `op_id` and loses the insert.

        `kind` is what the effect asks of the bucket, and its default is the owed effect
        every caller outside the admission path records — a grant, a clawback, a settle's
        return, applied unconditionally. The asked-for kinds are recorded by the two places
        that need the bucket's answer before they can return (`MovementKind`).

        `capacities` is the plan the effect was authorised under, and it is recorded so the
        apply lands the amount in the same unit the spend that placed it used. Omitted only
        by a caller with no plan to name — the billing layer's effects, which move the
        overage ledger and touch no window.

        `apply_after_commit` is False where the caller has to read the bucket's answer
        before it returns: an admission and a top-up land their own movements immediately
        after their transaction commits, and a callback that landed one first would leave
        them with nothing to read. The durability net is the same either way — the row is
        committed before this returns, and the sweeper is what applies anything a crash
        left behind.

        Where it *is* registered, a conflicting insert does not skip the apply. A
        conflicting insert means the fact was already recorded, which on a redelivery is
        normally "already applied too" — but on a row left `pending` by a crash it means
        "still owed", and picking that up here is what makes a redelivery of an old event
        self-healing rather than a job for the sweeper alone.

        **Zero is a real amount.** A settle whose work cost exactly what it held returns
        nothing and still has a mirror to bring level.
        """
        recorded = True
        try:
            async with session.begin_nested():
                session.add(
                    BalanceMovement(
                        op_id=op_id,
                        kind=kind,
                        reservation_id=reservation_id,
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

        if apply_after_commit:

            async def apply_now() -> None:
                await self.apply(op_id)

            queue_after_commit(session, apply_now)
        return recorded

    async def apply(self, op_id: str) -> bool:
        """Land one recorded effect, reporting whether this call was the one that moved it.

        The sweeper and the after-commit callback ask only "did anything still need doing";
        `land` is for the callers that need the answer the effect carries (§18.5).
        """
        return (await self.land(op_id)).applied

    async def reopen(self, op_id: str, *, at: datetime) -> bool:
        """Re-open a refused top-up for a fresh decision, reporting whether this call did.

        **A refusal is not a landing, so it is not the sort of fact a step can be told it
        already recorded.** Nothing moved, and the window the step asked from refills on a
        clock — so the same step run again later may well be affordable. The row's job is to
        make the intent durable *before* the decision, not to be a verdict on the step; the
        verdict is re-taken, and `effective_at` moves with it so the new one is priced at the
        instant it is actually taken rather than the one the refusal was taken at.

        Narrow on purpose. An owed effect is never refused, and an admission is answered once
        for the life of its action — its reservation has already been voided and its caller
        told. The one thing this exists for is a stepped action whose step runs again.
        """
        async with self._database.apart() as session:
            movement = await _locked_movement(session, op_id)
            if movement is None:
                raise LookupError(f"No movement is recorded as {op_id}.")
            if movement.state is not MovementState.REFUSED:
                return False
            if movement.kind is not MovementKind.TOP_UP:
                raise ValueError(f"Only a top-up is asked for again; {op_id} is not one.")
            movement.state = MovementState.PENDING
            movement.effective_at = at
            movement.applied_at = None
            await session.flush()
            return True

    async def land(self, op_id: str) -> Landing:
        """Bring one recorded effect to rest, exactly once, and report what it was.

        Own transaction, taken outside any caller's: the effect must not reach Redis before
        the row authorising it is committed, which is the ordering the whole module exists
        to enforce.

        **Two shapes, three kinds.** An owed effect lands whatever the balances are
        (`_ADJUST`). An asked-for one is a check that can refuse (§18.5): `_SPEND` under the
        movement's own name, whose answer is written onto the action's `credit_ledger` row
        in the same transaction as the debit — `ledger.admit` when the bucket allowed it,
        `ledger.void_reservation` when it did not — and the movement ends `applied` or
        `refused` to match, which is how a caller still waiting learns which happened. Where
        the action has closed in the meantime, what was debited is owed back instead.

        Idempotent under a crash at either of the two writes. If the row is already
        terminal, there is nothing to do and `spend` is `None`: the answer was recorded by
        whichever call got there first. If the operation's marker is already in Redis, the
        amount is not moved a second time — the script answers with the decision the first
        attempt took and this writes the mirror to match, which is all a replay is ever for.
        A *refusal* leaves no marker, because it took nothing to replay: only an allowed
        decision is one a second attempt must not take twice.
        """
        async with self._database.apart() as session:
            movement = await _locked_movement(session, op_id)
            if movement is None:
                raise LookupError(f"No movement is recorded as {op_id}.")
            if movement.state is not MovementState.PENDING:
                return Landing(state=movement.state, applied=False, spend=None)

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
            if movement.kind is MovementKind.ADJUST:
                return await self._land_owed(session, movement, rows, capacities, pool)
            return await self._land_asked(session, movement, rows, capacities, pool)

    async def _land_owed(
        self,
        session: AsyncSession,
        movement: BalanceMovement,
        rows: MirrorRows,
        capacities: Capacities,
        pool: Pool,
    ) -> Landing:
        """Land an effect the bucket does not judge: `_ADJUST`, whatever the balances are."""
        if movement.from_overage is None:
            # Every owed effect names the ledger whose transaction authorised it. A null one
            # is an asked-for movement recorded under the wrong kind, which is a defect here
            # rather than a state to interpret.
            raise ValueError(f"An owed movement names its ledger; {movement.op_id} does not.")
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
                extra={"op_id": movement.op_id, "user_id": str(movement.user_id)},
            )
        return Landing(state=MovementState.APPLIED, applied=True, spend=None)

    async def _land_asked(
        self,
        session: AsyncSession,
        movement: BalanceMovement,
        rows: MirrorRows,
        capacities: Capacities,
        pool: Pool,
    ) -> Landing:
        """Land an effect the bucket decides: an admission's hold or a stepped action's step."""
        if movement.reservation_id is None:
            raise ValueError(f"A {movement.kind.value} movement names the action it holds for.")
        if movement.kind is MovementKind.HOLD and movement.from_overage is None:
            # An admission lets §18.7's check order pick the ledger at this instant, which is
            # why its movement recorded none: the answer is written onto both rows below.
            source = SpendSource.ANY
        elif movement.from_overage is None:
            raise ValueError(f"A top-up draws its action's ledger; {movement.op_id} names none.")
        else:
            # A top-up comes from the source its action already drew and never the other one,
            # so a settlement returns everything to a single ledger (§18.5). An admission that
            # names a ledger draws only that one: purchased credits are named when the cost gate
            # refused the action, and §18.7's order would spend the very windows it ruled out.
            source = SpendSource.OVERAGE if movement.from_overage else SpendSource.WINDOWS

        spend = await self._engine.spend(
            session,
            movement.user_id,
            pool=pool,
            cost=-movement.amount,
            capacities=capacities,
            now=movement.effective_at,
            source=source,
            op_id=movement.op_id,
        )
        refused = spend.outcome is Outcome.BLOCKED
        # Written on both answers, because both moved the two clocks forward: a refusal
        # refills, and the mirror records what the bucket was actually left at.
        write_back(
            rows,
            to_overage=spend.from_overage,
            state=spend.state,
            overage=spend.overage_remaining,
            capacities=capacities,
        )
        holding = movement.kind is MovementKind.HOLD
        awaited = LedgerStatus.PENDING if holding else LedgerStatus.RESERVED
        # Locked until this commits, so the action cannot close under the answer it is given.
        entry = await ledger.entry_for(session, movement.reservation_id, lock=True)
        if entry is None or entry.status is not awaited:
            if not refused:
                # As of the instant they were taken, so the pair leaves the window as it was.
                await self.queue(
                    session,
                    op_id=f"return:{movement.op_id}",
                    user_id=movement.user_id,
                    pool=pool,
                    amount=-movement.amount,
                    from_overage=spend.from_overage,
                    at=movement.effective_at,
                    capacities=capacities,
                )
        elif holding and refused:
            # Asked for and refused: the action holds nothing, and its row says so.
            # Deleting it would leave the refusal unrecorded and its id reusable.
            await ledger.void_reservation(session, movement.reservation_id)
        elif holding:
            await ledger.admit(session, movement.reservation_id, from_overage=spend.from_overage)
        elif not refused:
            # The hold never covers credits that were not taken — the direction that would
            # refund a stepped action more than it was charged.
            await ledger.extend_hold(session, movement.reservation_id, -movement.amount)

        movement.state = MovementState.REFUSED if refused else MovementState.APPLIED
        if not refused:
            movement.from_overage = spend.from_overage
            movement.applied_at = datetime.now(UTC)
        await session.flush()
        return Landing(state=movement.state, applied=True, spend=spend)

    async def sweep(self, now: datetime) -> int:
        """Apply whatever is still owed, oldest first, and report how much was picked up.

        The backstop for every path that could not run its own callback: a process killed
        between a commit and its after-commit work, a failed apply, a row written by a
        release that did not yet know how to apply it. Each lands in a transaction of its
        own, and the sweep reads on to the end, so a movement that cannot land is passed over
        rather than keeping those behind it waiting.

        `now` is the sweep's own clock and is deliberately not the instant any effect is
        as-of: each movement carries its own `effective_at`, and a movement applied late
        must not look like it landed late (§18.4).
        """
        owed = (
            select(BalanceMovement.created_at, BalanceMovement.op_id)
            .where(BalanceMovement.state == MovementState.PENDING)
            .order_by(BalanceMovement.created_at, BalanceMovement.op_id)
            .limit(SWEEP_BATCH)
        )
        pending = applied = 0
        page = owed
        while True:
            async with self._database.session() as session:
                rows = list((await session.execute(page)).tuples())
            for _, op_id in rows:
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
            pending += len(rows)
            if len(rows) < SWEEP_BATCH:
                break
            created_at, op_id = rows[-1]
            page = owed.where(
                tuple_(BalanceMovement.created_at, BalanceMovement.op_id)
                > tuple_(literal(created_at), literal(op_id))
            )
        if pending:
            logger.info(
                "Movement sweep finished",
                extra={"pending": pending, "applied": applied, "at": now.isoformat()},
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
