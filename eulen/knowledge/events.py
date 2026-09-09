"""Recording what a turn consulted (§10.11, §10.1.1 requirement 3, §25.3).

**Without this, a quality regression caused by a silently unavailable source is
indistinguishable from a model regression.** That sentence is §10.1.1's, and it is the
entire justification for a table: the descent already knows what it consulted, the answer
already reflects it, and none of that survives the turn unless something writes it down.

**One row per rung, walked or skipped.** A record of only the successful rungs is a record
that reports a healthy hierarchy right up until the moment nothing is left in it. §25.3
monitors the distribution of these states for exactly that reason, and a distribution
missing its `not_checked` rows would show a stable mix while the descent quietly stopped
consulting anything.

**Writing these must not be able to fail a turn.** The answer has already streamed by the
time this runs; a telemetry write that raised would turn a successful, grounded, verified
answer into an error the student sees. Failure is logged and swallowed, which is the same
posture §25.2's cost stream takes for the same reason — measuring work is not allowed to
gate it.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.analytics.streams import RetrievalTelemetry, record_retrieval_events
from eulen.knowledge.models import RetrievalEvent
from eulen.knowledge.sources import Consultation

logger = logging.getLogger(__name__)


async def record(
    session: AsyncSession, generation_id: uuid.UUID, consultation: Consultation
) -> int:
    """Write one row per outcome. Returns how many were written.

    Does not commit — the caller owns the transaction, following every other write in this
    backend, so these rows land in the same unit of work as whatever else the caller is
    finishing.

    An empty consultation writes nothing and says so with a zero. That is an ungrounded
    turn: §10.2's classification decided no retrieval was needed, nothing was consulted,
    and five rows recording a decision nobody acted on would make the `not_checked`
    distribution mostly noise about greetings.

    **The same rows also stream to §4.5's retrieval-telemetry sink** (Phase 12). Postgres
    answers "what did this turn consult"; the stream is what makes §25.3's capability-state
    *distribution* — a question about millions of turns — answerable at all. The append is
    after the flush and cannot fail it, on the same posture the rest of this module takes.
    """
    for outcome in consultation.outcomes:
        session.add(
            RetrievalEvent(
                generation_id=generation_id,
                source=outcome.source.value,
                rung=outcome.rung,
                state=outcome.state,
                not_checked_reason=outcome.not_checked_reason,
                latency_ms=outcome.latency_ms,
                result_count=outcome.result_count,
            )
        )
    if consultation.outcomes:
        await session.flush()
        at = datetime.now(UTC)
        await record_retrieval_events(
            *(
                RetrievalTelemetry(
                    occurred_at=at,
                    generation_id=str(generation_id),
                    source=outcome.source.value,
                    rung=outcome.rung,
                    state=str(getattr(outcome.state, "value", outcome.state)),
                    latency_ms=outcome.latency_ms,
                    result_count=outcome.result_count,
                    not_checked_reason=outcome.not_checked_reason,
                )
                for outcome in consultation.outcomes
            )
        )
    return len(consultation.outcomes)


async def record_safely(
    session: AsyncSession, generation_id: uuid.UUID, consultation: Consultation
) -> int:
    """`record`, with the guarantee that it cannot fail the turn that called it.

    Separate from `record` rather than a flag on it, because the two have different callers
    with different obligations: the evaluation harness and the tests want a write that
    raises when it fails, and the turn path wants one that never does. A boolean parameter
    would put that choice at the call site where the wrong default is invisible.

    **Inside a savepoint, and that is the whole of the guarantee.** Catching the exception
    is not enough: a failed statement leaves the enclosing Postgres transaction aborted, so
    every later statement in it — and the caller's own commit — fails too. Swallowing the
    error without a savepoint would convert "telemetry could not be written" into "the turn
    could not be persisted", which is precisely the outcome this function exists to
    prevent. `begin_nested` issues a `SAVEPOINT` and rolls back to it, leaving the caller's
    transaction exactly as it was.
    """
    try:
        async with session.begin_nested():
            return await record(session, generation_id, consultation)
    except Exception:
        logger.warning(
            "Retrieval telemetry could not be written; the turn is unaffected",
            exc_info=True,
            extra={"generation_id": str(generation_id)},
        )
        return 0


__all__ = ["record", "record_safely"]
