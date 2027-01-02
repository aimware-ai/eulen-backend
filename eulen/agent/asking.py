"""Asking for Deep Research or Council, following it and cancelling it (§12.3, §13.2).

What a request does around the work itself, which a worker carries out: admit it, hand it to the
queue and say so honestly where the queue cannot be reached; follow its events; cancel it. The
app's routes and the Eulen Kit's are both made of these, so the two cannot come to differ.

**Whose thread it is asked in is the caller's to have proved**, as it is `deep_research.start`'s:
the app does through `chat.service.postable`. A Kit request has no thread yet, and its own is
opened here (`research_from_kit`, `council_from_kit`), in the transaction that admits the work.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription
from eulen.agent import council as council_work
from eulen.agent import deep_research, runs
from eulen.agent.jobs import RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
)
from eulen.agent.runtime import AgentRuntime
from eulen.chat import kit_threads
from eulen.chat.models import Thread
from eulen.chat.streaming import (
    TERMINAL,
    Event,
    GenerationStream,
    done,
    error,
    stopped,
)
from eulen.services.skills import Skill

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FromKit:
    """One question asked through the Eulen Kit (§16.7), and what came with it."""

    opening: kit_threads.Opening
    linked: kit_threads.Linked
    question: str
    attachment_ids: Sequence[uuid.UUID] = ()
    """The files sent with the question, kept with it."""

    material: str | None = None
    """The words of every file of the conversation. Neither kind of work reads attachments."""

    skills: Sequence[Skill] = ()
    instructions: str | None = None
    level: str | None = None


async def research_from_kit(
    runtime: AgentRuntime, *, user: User, subscription: Subscription, asked: FromKit
) -> uuid.UUID:
    """`research` in a thread of its own, opened with the run and tied to the request that asked
    for it, or not at all. Its id.

    The question is kept in the thread as its caller's message once the run has taken what was said
    before it, so the run reads it once, as its question."""
    async with runtime.database.session() as session:
        thread = await kit_threads.open_kit_thread(session, asked.opening)
        run = await deep_research.start(
            session,
            user=user,
            subscription=subscription,
            thread_id=thread.id,
            query=asked.question,
            confirmed=True,
            credit_service=runtime.credits,
            client=runtime.client,
            settings=runtime.settings,
            skills=asked.skills,
            material=asked.material,
            instructions=asked.instructions,
            level=asked.level,
        )
        run_id = run.id
        await kit_threads.ask(session, thread, asked.question, asked.attachment_ids)
        await asked.linked(session, thread.id, run_id)
    await _begin_research(runtime, run_id, subscription)
    return run_id


async def council_from_kit(
    runtime: AgentRuntime, *, user: User, subscription: Subscription, asked: FromKit
) -> uuid.UUID:
    """`research_from_kit`'s counterpart."""
    async with runtime.database.session() as session:
        thread = await kit_threads.open_kit_thread(session, asked.opening)
        convened = await council_work.start(
            session,
            user=user,
            subscription=subscription,
            thread_id=thread.id,
            question=asked.question,
            credit_service=runtime.credits,
            client=runtime.client,
            skills=asked.skills,
            material=asked.material,
            instructions=asked.instructions,
            level=asked.level,
        )
        session_id = convened.id
        await kit_threads.ask(session, thread, asked.question, asked.attachment_ids)
        await asked.linked(session, thread.id, session_id)
    await _begin_council(runtime, session_id, subscription)
    return session_id


async def research(
    runtime: AgentRuntime,
    *,
    user: User,
    subscription: Subscription,
    thread_id: uuid.UUID,
    query: str,
    confirmed: bool,
    skills: Sequence[Skill] = (),
    idempotency_key: str | None = None,
) -> uuid.UUID:
    """Start a Deep Research run (`deep_research.start`) and hand it to a worker. Its id."""
    async with runtime.database.session() as session:
        run = await deep_research.start(
            session,
            user=user,
            subscription=subscription,
            thread_id=thread_id,
            query=query,
            confirmed=confirmed,
            credit_service=runtime.credits,
            client=runtime.client,
            settings=runtime.settings,
            idempotency_key=idempotency_key,
            skills=skills,
        )
        run_id = run.id
    await _begin_research(runtime, run_id, subscription)
    return run_id


async def _begin_research(
    runtime: AgentRuntime, run_id: uuid.UUID, subscription: Subscription
) -> None:
    if not await _dispatch(runtime, RUN_DEEP_RESEARCH, run_id):
        await _abandon_research(runtime, run_id, subscription)
        raise errors.provider_unavailable()


async def council(
    runtime: AgentRuntime,
    *,
    user: User,
    subscription: Subscription,
    thread_id: uuid.UUID,
    question: str,
    skills: Sequence[Skill] = (),
    idempotency_key: str | None = None,
) -> uuid.UUID:
    """Convene a Council session (`council.start`) and hand it to a worker. Its id."""
    async with runtime.database.session() as session:
        convened = await council_work.start(
            session,
            user=user,
            subscription=subscription,
            thread_id=thread_id,
            question=question,
            credit_service=runtime.credits,
            client=runtime.client,
            idempotency_key=idempotency_key,
            skills=skills,
        )
        session_id = convened.id
    await _begin_council(runtime, session_id, subscription)
    return session_id


async def _begin_council(
    runtime: AgentRuntime, session_id: uuid.UUID, subscription: Subscription
) -> None:
    if not await _dispatch(runtime, RUN_COUNCIL, session_id):
        await _abandon_council(runtime, session_id, subscription)
        raise errors.provider_unavailable()


async def cancel_research(
    runtime: AgentRuntime, run_id: uuid.UUID, *, user_id: uuid.UUID, subscription: Subscription
) -> None:
    """Cancel the account's own run (`deep_research.request_cancel`), and announce it where no
    worker was holding it to do so."""
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None or run.user_id != user_id:
            raise errors.not_found()
        closed = await deep_research.request_cancel(runtime.credits, session, run, subscription)
        thread_id, batches = run.thread_id, run.batches_completed
        confidence = float(run.confidence or 0)
        thread = await session.get_one(Thread, thread_id)
    if closed:
        await deep_research.announce(
            runtime,
            run_id,
            thread_id,
            user_id,
            "cancelled",
            batches=batches,
            confidence=confidence,
            message_id=None,
            in_app=thread.kit_key_id is None,
        )


async def cancel_council(
    runtime: AgentRuntime, session_id: uuid.UUID, *, user_id: uuid.UUID, subscription: Subscription
) -> None:
    """`cancel_research`'s counterpart."""
    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id, with_for_update=True)
        if found is None or found.user_id != user_id:
            raise errors.not_found()
        closed = await council_work.request_cancel(runtime.credits, session, found, subscription)
        thread_id = found.thread_id
    if closed:
        await council_work.announce(runtime, session_id, thread_id, user_id, "cancelled")


def research_events(
    runtime: AgentRuntime, run_id: uuid.UUID, *, after: str | None = None
) -> AsyncGenerator[Event | None]:
    """A run's events, live, from `after` to its end."""

    async def ending() -> Event | None:
        async with runtime.database.session() as session:
            found = await session.get(DeepResearchRun, run_id)
        if found is None:
            return None
        if found.status is DeepResearchStatus.COMPLETED and found.message_id is not None:
            return done(message_id=str(found.message_id))
        if found.status is DeepResearchStatus.CANCELLED:
            return stopped(message_id="", by=str(found.user_id))
        if found.status is DeepResearchStatus.FAILED:
            return error(errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
        return None

    return _follow(runtime, run_id, after, ending)


def council_events(
    runtime: AgentRuntime, session_id: uuid.UUID, *, after: str | None = None
) -> AsyncGenerator[Event | None]:
    """A deliberation's events, live, from `after` to its end."""

    async def ending() -> Event | None:
        async with runtime.database.session() as session:
            row = await session.get(CouncilSession, session_id)
        if row is None:
            return None
        if row.status is CouncilStatus.COMPLETED:
            # Only a session the previous release completed after migration 0088 ran has no
            # message to name; it has ended all the same.
            return done(message_id=str(row.message_id) if row.message_id is not None else "")
        if row.status is CouncilStatus.CANCELLED:
            return stopped(message_id="", by=str(row.user_id))
        if row.status is CouncilStatus.FAILED:
            return error(errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
        return None

    return _follow(runtime, session_id, after, ending)


async def _follow(
    runtime: AgentRuntime,
    run_id: uuid.UUID,
    after: str | None,
    ending: Callable[[], Awaitable[Event | None]],
) -> AsyncGenerator[Event | None]:
    """A long job's events, live, from `after` to its end (§7.5); `None` is a silence.

    The mechanism a chat turn's reattachment uses (`conductor.generation_events`), over the
    stream a run publishes to under its own id. A run whose buffer has expired is told by its
    recorded outcome, so a late reattachment still ends."""
    assert runtime.hub is not None
    if not await runtime.stream.exists(str(run_id)):
        terminal = await ending()
        if terminal is not None:
            yield terminal
            return
    events = runtime.hub.follow(GenerationStream.key(str(run_id)), after=after)
    try:
        async for event in events:
            if event is None:
                # A worker can commit its outcome and lose the Redis terminal publish.
                # A surviving progress buffer must not leave its follower waiting forever.
                terminal = await ending()
                if terminal is not None:
                    yield terminal
                    return
                yield None
                continue
            yield event
            if event.kind in TERMINAL:
                return
    finally:
        await events.aclose()


async def _dispatch(runtime: AgentRuntime, job: str, target_id: uuid.UUID) -> bool:
    """Hand one admitted run to the long-running queue, and say whether it arrived.

    Unlike an attachment, a queued Deep Research run or Council session is **an action the
    student is waiting on**. A run no worker will ever pick up counts as running until the
    sweep closes it and never answers, so a request whose dispatch failed does not leave it
    pending the way an upload is — the caller closes the run and releases its action, and the
    student is told to try again. (A run a *scheduled task* launched is different: nobody is
    waiting on a response there, so it stays queued and the recovery sweep dispatches it.)
    """
    if runtime.queue_of is None:
        logger.warning("No job queue is configured; the run cannot be dispatched")
        return False
    return await runs.dispatch(runtime.queue, runtime.queue_of, job, target_id)


async def _release_unstarted(
    runtime: AgentRuntime,
    session: AsyncSession,
    reservation_id: uuid.UUID | None,
    subscription: Subscription,
) -> None:
    """Release an action whose work never started: nothing is charged for it (§18.5)."""
    if reservation_id is None:
        return
    await runtime.credits.release_by_id(
        session,
        subscription,
        reservation_id=reservation_id,
        at=datetime.now(UTC),
    )


async def _close_unstarted(
    runtime: AgentRuntime,
    session: AsyncSession,
    run: DeepResearchRun,
    subscription: Subscription,
    *,
    status: DeepResearchStatus,
    stop_reason: DeepResearchStopReason,
) -> None:
    run.status = status
    run.stop_reason = stop_reason
    run.finished_at = datetime.now(UTC)
    await _release_unstarted(runtime, session, run.reservation_id, subscription)


async def _abandon_research(
    runtime: AgentRuntime, run_id: uuid.UUID, subscription: Subscription
) -> None:
    """Close a run the broker never received, and release its action.

    Only while it is still `queued`: a dispatch that timed out may nonetheless have
    arrived, and a worker that already moved the run to `running` owns its settlement.
    """
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is not None and run.status is DeepResearchStatus.QUEUED:
            await _close_unstarted(
                runtime,
                session,
                run,
                subscription,
                status=DeepResearchStatus.FAILED,
                stop_reason=DeepResearchStopReason.FAILED,
            )
            await session.flush()


async def _abandon_council(
    runtime: AgentRuntime, session_id: uuid.UUID, subscription: Subscription
) -> None:
    """`_abandon_research`'s counterpart, for the same reason and under the same lock."""
    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id, with_for_update=True)
        if found is not None and found.status is CouncilStatus.QUEUED:
            found.status = CouncilStatus.FAILED
            found.finished_at = datetime.now(UTC)
            await _release_unstarted(runtime, session, found.reservation_id, subscription)
            await session.flush()


__all__ = [
    "FromKit",
    "cancel_council",
    "cancel_research",
    "council",
    "council_events",
    "council_from_kit",
    "research",
    "research_events",
    "research_from_kit",
]
