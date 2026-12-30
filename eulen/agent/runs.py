"""Running a long agentic job — a Deep Research run or a Council session — so that it can be
interrupted, resumed, cancelled and settled exactly once (§12.3, §13.2, §24.3).

A run is minutes of provider calls on a worker that can be stopped at any point, and a student
can ask it to stop at any point too. Four things have to be true at once, and each is a few lines
here rather than a property each caller re-derives:

**One executor at a time, and a stale one is harmless.** An executor takes a *lease* on the run's
row — a token and an expiry — and renews it while it works (`RunGuard`). Every write it makes
about the run is conditional on the token (`holds`), so an executor that stalled past its expiry
and was replaced finds its writes refused rather than overwriting the replacement's. The lease is
what lets a redelivered job, a recovery sweep's job and a job that was never lost all be sent to
the same run without any of them being able to do its work twice.

**Cancellation is a request that the executor finalises.** The cancel route records
`cancel_requested_at`; the executor asks the row before every provider call, stops before the
next one and closes the run as cancelled — charging for the work performed and
delivering nothing. A report is delivered and its run marked complete in **one transaction**
that re-reads the request under the row lock, so a Cancel and a delivery are ordered by who
takes the lock first and exactly one of them happens. Where no executor is alive to see the
request (`lease_is_live`), the cancel route closes the run itself, under the same lock.

**The money does not depend on the process.** See `metered.Turn.enable_write_ahead`: each call is
in the ledger the moment it completes, so what an interruption loses is progress, never cost, and
settlement is the idempotent sum of lines already written. A run that resumes makes Eulen's what
it is about to do again (`ledger.absorb_lines`), so a student pays for work once.

**A run no executor holds is found.** `dispatch` names its job by `(run, dispatch number)` so a
retried dispatch is one job; the recovery sweep (`eulen/agent/recovery.py`) dispatches again
any non-terminal run whose lease has lapsed and whose job is no longer in the queue.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import reservation_for
from eulen.accounts.subscriptions import Subscription
from eulen.agent.toolloop import StopRequestedError
from eulen.data.engine import Database
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.inference.metered import Turn as MeteredTurn

if TYPE_CHECKING:
    from arq import ArqRedis

logger = logging.getLogger(__name__)


class LeasedRun(Protocol):
    """The columns of `DeepResearchRun` and `CouncilSession` that a lease is made of."""

    id: uuid.UUID
    status: Any
    reservation_id: uuid.UUID | None
    cancel_requested_at: datetime | None
    lease_token: uuid.UUID | None
    lease_expires_at: datetime | None
    dispatches: int


@dataclass(frozen=True, slots=True)
class Outcome:
    """What one executor's attempt at a run came to, for the job that ran it."""

    status: str
    """`completed`, `cancelled`, `failed`, `terminal` (nothing left to do), `leased` (another
    executor holds the run), or `lost` (this executor's lease was taken over)."""

    retry_after: float | None = None
    """For `leased`: when the lease the other executor holds will have lapsed."""


class LeaseLostError(StopRequestedError):
    """Another executor holds the run now (or it is no longer running): stop, write nothing."""


def lease_is_live(run: LeasedRun, now: datetime) -> bool:
    """Whether some executor holds the run and has not let its lease lapse."""
    return (
        run.lease_token is not None
        and run.lease_expires_at is not None
        and run.lease_expires_at > now
    )


def grant(run: LeasedRun, now: datetime, seconds: float) -> uuid.UUID:
    """Give `run` to a new executor and return its token. The caller holds the row lock."""
    token = uuid.uuid4()
    run.lease_token = token
    run.lease_expires_at = now + timedelta(seconds=seconds)
    return token


def surrender(run: LeasedRun) -> None:
    """Take the lease off `run` — the executor is done with it, whichever way it ended."""
    run.lease_token = None
    run.lease_expires_at = None


def holds(run: LeasedRun, token: uuid.UUID) -> bool:
    """Whether `token` is still the lease on `run`: the fence on every write an executor makes."""
    return run.lease_token == token


async def settle_or_release(
    metering: CreditService,
    session: AsyncSession,
    run: LeasedRun,
    subscription: Subscription,
    *,
    at: datetime,
    turn: MeteredTurn | None = None,
) -> None:
    """Close the action of a run that is ending without a delivery. The caller holds the row lock.

    `turn` is the work of the executor that is ending the run; where nobody is executing it, its
    action is read from the ledger. A run that performed work is charged for exactly that
    (§12.3); one that performed none is charged nothing — a release, as a run that never
    started has always been.
    """
    action = turn.reservation if turn is not None else None
    if action is None and run.reservation_id is not None:
        action = await reservation_for(session, run.reservation_id)
    if action is None:
        return
    calls = turn.recorded if turn is not None else ()
    resolved = turn.resolved if turn is not None else ()
    unresolved = turn.unresolved if turn is not None else ()
    if calls or await metering.student_spend(session, action.id) > 0:
        await metering.settle(
            session,
            subscription,
            reservation=action,
            calls=calls,
            at=at,
            resolved=resolved,
            unresolved=unresolved,
        )
    else:
        await metering.release(
            session,
            subscription,
            reservation=action,
            at=at,
            resolved=resolved,
            unresolved=unresolved,
        )


class RunGuard:
    """Keeps an executor's lease alive, and tells it when it must stop.

    Used as an async context manager around the work: a background task renews the lease
    every `heartbeat_seconds`, so a live executor keeps its run and a dead one's lapses.

    `check` is the question the executor asks **before every provider call and every round**,
    and it is answered from the row itself, under no lock: has the student asked for this to
    stop, and is this executor still the one that holds it? It raises `StopRequestedError` for
    the first and `LeaseLostError` for the second. Because it is asked of the row each time, a
    Cancel is seen before the very next call rather than within some polling interval. It
    cannot interrupt a provider call already in flight — cancelling one mid-stream would leave
    its cost unrecorded — so what a Cancel waits for is at most that one call.
    """

    def __init__(
        self,
        database: Database,
        model: type[Any],
        run_id: uuid.UUID,
        token: uuid.UUID,
        *,
        running: StrEnum,
        lease_seconds: float,
        heartbeat_seconds: float,
    ) -> None:
        self._database = database
        self._model = model
        self._run_id = run_id
        self._token = token
        self._running = running
        self._lease = lease_seconds
        self._heartbeat = heartbeat_seconds
        self._task: asyncio.Task[None] | None = None
        self.cancelled = False
        self.lost = False

    async def __aenter__(self) -> RunGuard:
        self._task = asyncio.create_task(self._renew())
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def stopped(self) -> bool:
        """Whether the executor must stop — the tool loop's `should_stop`."""
        try:
            await self.check()
        except (StopRequestedError, LeaseLostError):
            return True
        return False

    async def check(self) -> None:
        """Raise if the executor must stop before its next step."""
        if self.lost:
            raise LeaseLostError
        async with self._database.session() as session:
            found = await session.execute(
                select(
                    self._model.lease_token, self._model.status, self._model.cancel_requested_at
                ).where(self._model.id == self._run_id)
            )
            row = found.first()
        if row is None or row[0] != self._token or row[1] != self._running:
            self.lost = True
            raise LeaseLostError
        if row[2] is not None:
            self.cancelled = True
            raise StopRequestedError

    async def _renew(self) -> None:
        while True:
            await asyncio.sleep(self._heartbeat)
            try:
                async with self._database.session() as session:
                    renewed = await session.execute(
                        update(self._model)
                        .where(
                            self._model.id == self._run_id,
                            self._model.lease_token == self._token,
                            self._model.status == self._running,
                        )
                        .values(lease_expires_at=datetime.now(UTC) + timedelta(seconds=self._lease))
                        .returning(self._model.id)
                    )
                    held = renewed.first() is not None
            except Exception:
                logger.warning(
                    "A run's lease could not be renewed; trying again",
                    exc_info=True,
                    extra={"agent_run_id": str(self._run_id)},
                )
                continue
            if not held:
                self.lost = True
                return


def job_id(job: str, target_id: uuid.UUID, dispatch: int) -> str:
    """The queue's name for one dispatch of one run: the same run and dispatch number is the
    same job, so a retried dispatch cannot enqueue it twice."""
    return f"{job}:{target_id}:{dispatch}"


async def dispatch(
    queue: ArqRedis | None,
    queue_of: Callable[[str], str],
    job: str,
    target_id: uuid.UUID,
    dispatch_number: int = 0,
) -> bool:
    """Hand one run to the long-running queue, and say whether it arrived.

    `False` for no queue or an unreachable broker. Whether that matters is the caller's: the
    request that admitted the run closes it, charging nothing (`router._abandon_*`), while a task's
    occurrence leaves it queued for the recovery sweep, which will find it.
    """
    if queue is None:
        logger.warning("No job queue is reachable; the run cannot be dispatched")
        return False
    try:
        await queue.enqueue_job(
            job,
            str(target_id),
            _queue_name=queue_of(job),
            _job_id=job_id(job, target_id, dispatch_number),
        )
    except BROKER_UNAVAILABLE:
        logger.warning(
            "A reserved run could not be enqueued",
            exc_info=True,
            extra={"agent_job": job, "agent_run_id": str(target_id)},
        )
        return False
    return True


__all__ = [
    "LeaseLostError",
    "LeasedRun",
    "Outcome",
    "RunGuard",
    "dispatch",
    "grant",
    "holds",
    "job_id",
    "lease_is_live",
    "settle_or_release",
    "surrender",
]
