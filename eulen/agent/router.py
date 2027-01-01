"""Phase 10's `/v1` routes: Deep Research, Council, agent tasks, Eulen's skill library and
study groups (§26.2).

**Every cost-incurring route takes `ConsumingPrincipalDep`** (§6.2), matching
`chat/router.py`'s own convention exactly.

**Deep Research and Council are each admitted synchronously in the request path, then
dispatch the actual run to the `long_running` queue** — admission is the part §18.5
requires to happen before any expensive work, and it is cheap; the research or
deliberation itself is what takes minutes and belongs on a worker (§24.1).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Request, Response, status
from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue, content_language, errors
from eulen.accounts import pictures as account_pictures
from eulen.accounts import standing as account_standing
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    IdempotencyKey,
    Principal,
    PrincipalBeforeConsentDep,
    PrincipalDep,
    require_consent,
    require_credit_consumption,
)
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.models import PresenceMode, ProfilePicture, User
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.schemas import PictureResponse
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import (
    council,
    council_trail,
    deep_research,
    presence,
    runs,
    study_groups,
    tasks,
    trail,
)
from eulen.agent import pictures as group_pictures
from eulen.agent.council_trail import CouncilTrailResponse
from eulen.agent.jobs import RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    CouncilTake,
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
    GroupRole,
    ScheduledTask,
    StudyGroup,
    StudyGroupCardSet,
    StudyGroupMember,
    TaskKind,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.agent.queries import describe_run
from eulen.agent.runtime import AgentRuntime, runtime_of
from eulen.agent.schemas import (
    CopiedCardSetResponse,
    CouncilRequest,
    CouncilResponse,
    CouncilTakeResponse,
    DeepResearchRequest,
    DeepResearchResponse,
    GroupCardResponse,
    GroupCardSetPage,
    GroupCardSetResponse,
    InvitePreviewRequest,
    InvitePreviewResponse,
    InviteRequest,
    InviteResponse,
    MemberResponse,
    OpenInviteResponse,
    OwnPresenceResponse,
    PersonPresenceResponse,
    PresenceModeRequest,
    PresenceResponse,
    PresenceSnapshotResponse,
    RedeemInviteRequest,
    ReportRequest,
    ReportResponse,
    SkillCategoryResponse,
    SkillLibraryResponse,
    SkillMatchRequest,
    SkillMatchResponse,
    SkillResponse,
    StudyGroupPatch,
    StudyGroupRequest,
    StudyGroupResponse,
    TaskCapabilities,
    TaskRequest,
    TaskResponse,
    TaskRunResponse,
    TaskUpdate,
)
from eulen.agent.trail import DeepResearchTrailResponse
from eulen.chat import conductor
from eulen.chat import service as chat_service
from eulen.chat.models import Message
from eulen.chat.schemas import (
    MAX_PAGE_SIZE,
    THREAD_PAGE_SIZE,
    GroupThreadPage,
    ThreadResponse,
)
from eulen.chat.streaming import (
    KEEP_ALIVE,
    SSE_HEADERS,
    TERMINAL,
    Event,
    EventKind,
    EventStreamResponse,
    GenerationStream,
    council_progress,
    done,
    ended_when_unreadable,
    error,
    research_progress,
    resume_cursor,
    stopped,
    while_admitted,
)
from eulen.data.base import shown, unknown_label
from eulen.data.engine import Database
from eulen.services import pagination
from eulen.services import skills as skill_library
from eulen.services.diagrams import inline_diagrams

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["agent"])


# --------------------------------------------------------------------- Deep Research ---


@router.post("/threads/{thread_id}/deep-research", summary="Start a Deep Research run")
async def start_deep_research(
    request: Request,
    principal: ConsumingPrincipalDep,
    thread_id: uuid.UUID,
    body: DeepResearchRequest,
    idempotency_key: IdempotencyKey = None,
) -> DeepResearchResponse:
    """§32.21: every tenant filter is application code, and this is the one for a
    thread — `chat_service.postable`, the same participant check `chat/router.py` sends a
    turn through, so a run can be pointed only at a thread the caller may post in.

    In a shared thread that is the creator and any `contributor` or owner of its group,
    and the run is entirely theirs (§16.5): it is gated and admitted against *their*
    entitlements and windows — a Plus participant cannot start a Max-sized run in
    someone else's thread — and its report is authored by them."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        thread = await chat_service.postable(
            session,
            thread_id,
            principal.user_id,
            entitled=principal.entitlements.capabilities.study_group_membership,
        )
        run = await deep_research.start(
            session,
            user=principal.user,
            subscription=principal.entitlements.subscription,
            thread_id=thread.id,
            query=body.query,
            confirmed=body.confirmed,
            credit_service=runtime.credits,
            client=runtime.client,
            settings=runtime.settings,
            idempotency_key=idempotency_key,
            skills=skill_library.checked(body.skills),
        )
        run_id = run.id
    if not await _dispatch(runtime, RUN_DEEP_RESEARCH, run_id):
        await _abandon_deep_research(runtime, run_id, principal.entitlements.subscription)
        raise errors.provider_unavailable()
    described = await _deep_research_response(runtime.database, run_id, principal.user_id)
    await _announce_working(runtime, described)
    return described


async def _announce_working(runtime: AgentRuntime, run: DeepResearchResponse) -> None:
    """Tell everyone watching the thread that a run is working in it, as soon as it is.

    Its progress reaches the activity stream only when a round finishes, and its ending when
    it ends (`deep_research.announce`), so without this a participant with the thread already
    open would not see a run — or be able to tell whose it is — for a whole round. Only once
    it is dispatched, because a run the broker never received is closed by this request, and
    only while it is working: a retried request can name a run that has already ended. A
    stale `queued` is the worst a lost race with the worker's first round can leave, and that
    round's own event corrects it. A watcher that does not know the run reads it with the
    thread (`ThreadDetail.research_runs`).

    After the commit, and never able to fail the request: the row already says the same."""
    if run.status not in (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING):
        return
    event = research_progress(
        batches_completed=run.batches_completed,
        confidence=float(run.confidence or 0),
        run_id=str(run.id),
        status=run.status.value,
    )
    try:
        await runtime.activity.publish(str(run.thread_id), event)
    except Exception:
        logger.warning(
            "A run's start could not be announced; its row says it",
            exc_info=True,
            extra={"deep_research_run_id": str(run.id)},
        )


@router.get("/deep-research/{run_id}", summary="Read a Deep Research run")
async def get_deep_research(
    request: Request, principal: PrincipalDep, run_id: uuid.UUID
) -> DeepResearchResponse:
    runtime = runtime_of(request)
    return await _deep_research_response(runtime.database, run_id, principal.user_id)


@router.get("/deep-research/{run_id}/trail", summary="Read a Deep Research run's activity trail")
async def get_deep_research_trail(
    request: Request, principal: PrincipalDep, run_id: uuid.UUID
) -> DeepResearchTrailResponse:
    """What the run has done so far, step by step, as its student is shown it while it works
    (`eulen/agent/trail.py`) — for a page opened after the run started, or reopened.

    Read by the same rule as the run itself: its student alone. `last_seq` is where to pick the
    live stream up from; `DeepResearchTrailResponse` says how to apply what follows so the client
    holds exactly the stored trail. The whole trail, in order: a run's allowances bound it (63
    steps at the defaults), so it is never paged."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is None or run.user_id != principal.user_id:
            raise errors.not_found()
        return await trail.snapshot(session, run)


async def _deep_research_response(
    database: Database, run_id: uuid.UUID, user_id: uuid.UUID
) -> DeepResearchResponse:
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is None or run.user_id != user_id:
            raise errors.not_found()
        return await describe_run(session, run)


@router.post("/deep-research/{run_id}/cancel", summary="Cancel a Deep Research run")
async def cancel_deep_research(
    request: Request, principal: PrincipalBeforeConsentDep, run_id: uuid.UUID
) -> DeepResearchResponse:
    """First-class cancellation (§12.3), decided under the run's row lock. Open before consent
    (§5.7): it only stops work.

    The request is recorded, and the worker that holds the run sees it before its next provider
    call, stops there, charges the run for the work actually performed and delivers
    nothing. The delivery of a report and
    this request contend for the same lock, so exactly one of them wins: a Cancel that arrives
    first means no report, and one that arrives after the report was committed finds a
    finished run and changes nothing.

    **A run no worker is holding is closed here**, because nothing else will do it promptly:
    one still queued, or one whose worker died. It is charged for what it performed — nothing,
    for a run that never started (§18.5: a cancelled operation never leaves a student charged
    for work not done)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None or run.user_id != principal.user_id:
            raise errors.not_found()
        closed = await deep_research.request_cancel(
            runtime.credits, session, run, principal.entitlements.subscription
        )
        thread_id, batches = run.thread_id, run.batches_completed
        confidence = float(run.confidence or 0)
    if closed:
        await deep_research.announce(
            runtime,
            run_id,
            thread_id,
            principal.user_id,
            "cancelled",
            batches=batches,
            confidence=confidence,
            message_id=None,
        )
    return await _deep_research_response(runtime.database, run_id, principal.user_id)


def _admitted(runtime: AgentRuntime, user_id: uuid.UUID) -> Callable[[], Awaitable[bool]]:
    """Whether `user_id` may still use the account, asked again while a stream is open (§5.8)."""

    async def ask() -> bool:
        async with runtime.database.session() as session:
            return await account_standing.admitted(session, user_id)

    return ask


async def _follow_run(
    runtime: AgentRuntime,
    run_id: uuid.UUID,
    after: str | None,
    ending: Callable[[], Awaitable[Event | None]],
) -> AsyncGenerator[str]:
    """A long job's events as SSE frames, live, from `after` to its end (§7.5).

    The mechanism a chat turn's reattachment uses (`conductor.follow_generation`), over the
    stream a run publishes to under its own id. A run whose buffer has expired is told by its
    recorded outcome, so a late reattachment still ends."""
    assert runtime.hub is not None
    if not await runtime.stream.exists(str(run_id)):
        terminal = await ending()
        if terminal is not None:
            yield terminal.sse()
            return
    events = runtime.hub.follow(GenerationStream.key(str(run_id)), after=after)
    try:
        async for event in events:
            if event is None:
                # A worker can commit its outcome and lose the Redis terminal publish.
                # A surviving progress buffer must not leave its follower waiting forever.
                terminal = await ending()
                if terminal is not None:
                    yield terminal.sse()
                    return
                yield KEEP_ALIVE
                continue
            yield event.sse()
            if event.kind in TERMINAL:
                return
    finally:
        await events.aclose()


@router.get(
    "/deep-research/{run_id}/stream",
    summary="Follow a Deep Research run (SSE)",
    response_class=EventStreamResponse,
)
async def follow_deep_research(
    request: Request,
    principal: PrincipalDep,
    run_id: uuid.UUID,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> EventStreamResponse:
    """The run as it happens — its activity trail step by step (`research_trail`, and
    `research_trail_reset` when a resumed run drops steps it is redoing), one `research_progress`
    per finished round, then the delivered report as `delta`s and its ending — resumable with
    `Last-Event-ID`. Only the student who started the run; everyone who shares its thread sees
    its progress on `GET /v1/threads/{id}/activity`. A page opening on a run that has already
    started reads `GET /v1/deep-research/{id}/trail` and follows this from its beginning."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is None or run.user_id != principal.user_id:
            raise errors.not_found()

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

    return EventStreamResponse(
        ended_when_unreadable(
            while_admitted(
                _follow_run(runtime, run_id, resume_cursor(last_event_id), ending),
                _admitted(runtime, principal.user_id),
            )
        ),
        headers=SSE_HEADERS,
    )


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


async def _abandon_deep_research(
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


# ----------------------------------------------------------------------------- Council ---


@router.post("/threads/{thread_id}/council", summary="Ask Council in a thread")
async def start_council(
    request: Request,
    principal: ConsumingPrincipalDep,
    thread_id: uuid.UUID,
    body: CouncilRequest,
    idempotency_key: IdempotencyKey = None,
) -> CouncilResponse:
    """Council as a mode of Chat (founder, 2026-12-15): the student asks in a thread, the
    deliberation runs in the background, and its answer is delivered into that thread.

    The thread rule is Deep Research's (`start_deep_research`): `chat_service.postable`, so a
    session can be asked only in a thread the caller may post in — in a shared thread, its
    creator and any `contributor` or owner of its group — and it is gated and admitted against
    *their* entitlements and windows, and its answer authored by them (§16.5). A new chat is a
    thread first (`POST /v1/threads`), exactly as Deep Research's is."""
    if not entitlements_for(principal.entitlements.subscription).council:
        raise errors.not_entitled()
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        thread = await chat_service.postable(
            session,
            thread_id,
            principal.user_id,
            entitled=principal.entitlements.capabilities.study_group_membership,
        )
        session_row = await council.start(
            session,
            user=principal.user,
            subscription=principal.entitlements.subscription,
            thread_id=thread.id,
            question=body.question,
            credit_service=runtime.credits,
            client=runtime.client,
            idempotency_key=idempotency_key,
            skills=skill_library.checked(body.skills),
        )
        session_id = session_row.id
    if not await _dispatch(runtime, RUN_COUNCIL, session_id):
        await _abandon_council(runtime, session_id, principal.entitlements.subscription)
        raise errors.provider_unavailable()
    described = await _council_response(
        runtime.database,
        session_id,
        principal.user_id,
        diagram_max_characters=runtime.settings.diagram_max_characters,
    )
    await _announce_convening(runtime, described)
    return described


async def _announce_convening(runtime: AgentRuntime, convened: CouncilResponse) -> None:
    """Tell everyone watching the thread that a deliberation is under way in it, for the reason
    `_announce_working` tells them of a Deep Research run: only once it is dispatched, only while
    it is working, after the commit, and never able to fail the request."""
    if convened.status not in (CouncilStatus.QUEUED, CouncilStatus.RUNNING):
        return
    try:
        await runtime.activity.publish(
            str(convened.thread_id),
            council_progress(session_id=str(convened.id), status=convened.status.value),
        )
    except Exception:
        logger.warning(
            "A Council session's start could not be announced; its row says it",
            exc_info=True,
            extra={"council_session_id": str(convened.id)},
        )


async def _abandon_council(
    runtime: AgentRuntime, session_id: uuid.UUID, subscription: Subscription
) -> None:
    """`_abandon_deep_research`'s counterpart, for the same reason and under the same lock."""
    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id, with_for_update=True)
        if found is not None and found.status is CouncilStatus.QUEUED:
            found.status = CouncilStatus.FAILED
            found.finished_at = datetime.now(UTC)
            await _release_unstarted(runtime, session, found.reservation_id, subscription)
            await session.flush()


@router.get("/council/sessions/{session_id}", summary="Read a Council session")
async def get_council(
    request: Request, principal: PrincipalDep, session_id: uuid.UUID
) -> CouncilResponse:
    """A session and every take and review in full, its student's alone (others are told
    `not_found`) — what a client shows behind a trail step's "read this perspective", and where a
    link to a session finds its thread (`thread_id`) and answer (`message_id`)."""
    runtime = runtime_of(request)
    return await _council_response(
        runtime.database,
        session_id,
        principal.user_id,
        diagram_max_characters=runtime.settings.diagram_max_characters,
    )


@router.get("/council/sessions/{session_id}/trail", summary="Read a Council session's trail")
async def get_council_trail(
    request: Request, principal: PrincipalDep, session_id: uuid.UUID
) -> CouncilTrailResponse:
    """What the deliberation has done so far, step by step, as its student is shown it while it
    works (`eulen/agent/council_trail.py`) — for a page opened after it started, or reopened.

    Read by the same rule as the session itself: its student alone. `last_seq` is where to pick
    the live stream up from; `CouncilTrailResponse` says how to apply what follows. The whole
    trail, in order: a session's panel bounds it (10 steps at the default), so it is never
    paged."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id)
        if found is None or found.user_id != principal.user_id:
            raise errors.not_found()
        return await council_trail.snapshot(session, found)


async def _council_response(
    database: Database,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    diagram_max_characters: int,
) -> CouncilResponse:
    async with database.session() as session:
        found = await session.get(CouncilSession, session_id)
        if found is None or found.user_id != user_id:
            raise errors.not_found()
        # Where the answer is, which is where the session was asked unless its student has since
        # lost access to that thread — then it is their own copy (§16.5.1), as `describe_run`
        # says of a Deep Research report.
        delivered = await session.get(Message, found.message_id) if found.message_id else None
        # Ordered by stage then position, not by `created_at`: a stage's rows are written in
        # one transaction and share its `now()`, so `created_at` alone left the display order
        # to the database. `position` is each row's panelist within the stage, the order the
        # reviews' "Take N" refers to and the order a reader should see (§13.2) — and it is
        # returned as well as ordered by, so a client resolves a review's "Take N" from the row
        # rather than from where it happens to sit in the list.
        takes = await session.execute(
            select(CouncilTake)
            .where(CouncilTake.session_id == session_id)
            .order_by(CouncilTake.stage, CouncilTake.position)
        )
        return CouncilResponse(
            id=found.id,
            thread_id=delivered.thread_id if delivered is not None else found.thread_id,
            user_id=found.user_id,
            question=found.question,
            status=found.status,
            message_id=found.message_id,
            created_at=found.created_at,
            takes=[
                CouncilTakeResponse(
                    stage=take.stage.value,
                    position=take.position,
                    agent_role=take.agent_role,
                    content=take.content,
                    diagrams=inline_diagrams(take.content, max_characters=diagram_max_characters),
                )
                for take in takes.scalars().all()
            ],
            finished_at=found.finished_at,
            skills=tuple(
                found.applied_skills if found.applied_skills is not None else found.skills
            ),
            cancel_requested=found.cancel_requested_at is not None
            and found.status in (CouncilStatus.QUEUED, CouncilStatus.RUNNING),
        )


@router.post("/council/sessions/{session_id}/cancel", summary="Cancel a Council deliberation")
async def cancel_council(
    request: Request, principal: PrincipalBeforeConsentDep, session_id: uuid.UUID
) -> CouncilResponse:
    """Cancel a deliberation, by the contract `cancel_deep_research` documents, open before consent
    as it is: the request is
    recorded under the row lock, the worker that holds the session stops before its next call
    and settles what it did, and a session no worker holds is closed here — and announced, on
    its stream and its thread's, as the worker would have."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id, with_for_update=True)
        if found is None or found.user_id != principal.user_id:
            raise errors.not_found()
        closed = await council.request_cancel(
            runtime.credits, session, found, principal.entitlements.subscription
        )
        thread_id = found.thread_id
    if closed:
        await council.announce(runtime, session_id, thread_id, principal.user_id, "cancelled")
    return await _council_response(
        runtime.database,
        session_id,
        principal.user_id,
        diagram_max_characters=runtime.settings.diagram_max_characters,
    )


@router.get(
    "/council/sessions/{session_id}/stream",
    summary="Follow a Council deliberation (SSE)",
    response_class=EventStreamResponse,
)
async def follow_council(
    request: Request,
    principal: PrincipalDep,
    session_id: uuid.UUID,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> EventStreamResponse:
    """The deliberation as it happens — its activity trail step by step (`council_trail`), then
    the delivered answer as `delta`s and `done` with the answer's `message_id` — resumable with
    `Last-Event-ID`. Only the student who asked; everyone who shares its thread sees it start and
    end on `GET /v1/threads/{id}/activity` (`council_progress`). A page opening on a session that
    has already started reads `GET /v1/council/sessions/{id}/trail` and follows this from its
    beginning."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id)
        if found is None or found.user_id != principal.user_id:
            raise errors.not_found()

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

    return EventStreamResponse(
        ended_when_unreadable(
            while_admitted(
                _follow_run(runtime, session_id, resume_cursor(last_event_id), ending),
                _admitted(runtime, principal.user_id),
            )
        ),
        headers=SSE_HEADERS,
    )


# ---------------------------------------------------------------- agent tasks ---


@router.post("/tasks", summary="Create a standing agent task")
async def create_task(
    request: Request,
    principal: ConsumingPrincipalDep,
    body: TaskRequest,
    idempotency_key: IdempotencyKey = None,
) -> TaskResponse:
    """The thread a task hands off from must be the caller's own (§32.21) — the same lookup
    Deep Research's own start route uses — and a task given none opens one of its own
    (`tasks.create`). Its skills are Eulen's, so every plan may name any of them: checked only
    against the library and the one-per-category rule (§15.6).

    `Idempotency-Key` makes a resend return the task the first request created, as Council's
    start does (§26.3). A refusal is `422 invalid_scope` with `details.code` (`tasks.TaskRefusal`)
    beside `details.reason`."""
    runtime = runtime_of(request)
    chosen = skill_library.checked(body.skills)
    async with runtime.database.session() as session:
        thread_id: uuid.UUID | None = None
        if body.thread_id is not None:
            thread = await chat_service.thread_for(session, body.thread_id, principal.user_id)
            if thread is None:
                raise errors.not_found()
            thread_id = thread.id
        await catalogue.known_course(session, body.course_id, principal.user)
        try:
            task = await tasks.create(
                session,
                user=principal.user,
                subscription=principal.entitlements.subscription,
                thread_id=thread_id,
                kind=body.kind,
                instruction=body.instruction,
                schedule_kind=body.schedule_kind,
                timezone_name=body.timezone,
                rrule=body.rrule,
                deadline_at=body.deadline_at,
                prepare_before_minutes=body.lead_minutes(body.kind),
                monitoring_target_url=body.monitoring_target_url,
                skills=chosen,
                max_active=runtime.settings.agent_tasks_max_per_user,
                run_now=body.run_now,
                idempotency_key=idempotency_key,
                course_id=body.course_id,
            )
        except tasks.TaskValidationError as error:
            raise _refused(error) from error
        return _task_response(runtime, task)


def _refused(error: tasks.TaskValidationError) -> errors.ApiError:
    """A task's refusal as the route answers it: its code for a client, its reason for a
    developer."""
    return errors.invalid_scope(str(error), code=error.code.value)


@router.get("/tasks", summary="List standing agent tasks")
async def list_tasks(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
    statuses: Annotated[list[TaskStatus] | None, Query(alias="status")] = None,
    course_id: uuid.UUID | None = None,
) -> list[TaskResponse]:
    """The caller's own tasks, newest first, cursor-paginated (§14.1, §26.3; frontend-driven
    enhancement, 2026-12-09).

    `status`, repeatable, keeps only tasks in those statuses — `status=active&status=paused` is
    what counts against the account's limit. `course_id` keeps the tasks preparing for that
    course, which is a course page's list. Ordered by `(created_at, id)` descending over
    `ix_scheduled_tasks_user_id_created_at`, with the next page announced on the `Link` and
    `X-Next-Cursor` headers (`services/pagination.py`). Not gated on the entitlement: a downgraded
    student's tasks are dormant, never hidden from them (§14.5, §19.5).
    """
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    filters: list[ColumnElement[bool]] = [ScheduledTask.status.in_(statuses)] if statuses else []
    if course_id is not None:
        filters.append(ScheduledTask.course_id == course_id)
    async with runtime.database.session() as session:
        found = await session.execute(
            select(ScheduledTask)
            .where(
                ScheduledTask.user_id == principal.user_id,
                *filters,
                *pagination.after(ScheduledTask.created_at, ScheduledTask.id, position),
            )
            .order_by(ScheduledTask.created_at.desc(), ScheduledTask.id.desc())
            .limit(limit + 1)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
    page = pagination.paged(
        rows, limit, lambda row: pagination.Cursor(at=row.created_at, id=row.id)
    )
    pagination.announce(request, response, page.next)
    return [_task_response(runtime, task) for task in page.items]


@router.get("/tasks/{task_id}", summary="Read a standing agent task")
async def get_task(request: Request, principal: PrincipalDep, task_id: uuid.UUID) -> TaskResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        if task is None or task.user_id != principal.user_id:
            raise errors.not_found()
        return _task_response(runtime, task)


@router.put("/tasks/{task_id}", summary="Edit a standing agent task")
async def update_task(
    request: Request, principal: ConsumingPrincipalDep, task_id: uuid.UUID, body: TaskUpdate
) -> TaskResponse:
    """Replace what a student may change on an active or paused task (§14.1: "can cancel or edit
    a standing task at any time"), validated as a create is (`tasks.update`).

    Read under `FOR UPDATE`, so an edit and a pause, a resume or another edit of the same task
    are one after the other rather than interleaved."""
    runtime = runtime_of(request)
    chosen = skill_library.checked(body.skills)
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id, with_for_update=True)
        if task is None or task.user_id != principal.user_id:
            raise errors.not_found()
        try:
            await tasks.update(
                session,
                task,
                subscription=principal.entitlements.subscription,
                instruction=body.instruction,
                schedule_kind=body.schedule_kind,
                timezone_name=body.timezone,
                rrule=body.rrule,
                deadline_at=body.deadline_at,
                prepare_before_minutes=body.lead_minutes(task.kind),
                monitoring_target_url=body.monitoring_target_url,
                skills=chosen,
            )
        except tasks.TaskValidationError as error:
            raise _refused(error) from error
        return _task_response(runtime, task)


@router.patch("/tasks/{task_id}", summary="Pause, resume, or cancel a task")
async def patch_task(
    request: Request,
    principal: PrincipalBeforeConsentDep,
    task_id: uuid.UUID,
    action: str = Query(pattern="^(pause|resume|cancel)$"),
) -> TaskResponse:
    """Pause, resume or cancel the caller's own task (§14.1).

    Read under `FOR UPDATE`, as an edit reads it (`update_task`), so a pause, a resume, a cancel
    and an edit of the same task are one after the other: a resume never computes its next
    occurrence from a rule an edit is replacing and books it after that edit commits.

    Stopping one is open before consent (§5.7). Resuming one asks for what starting one does."""
    if action == "resume":
        await require_consent(request, principal.user_id)
        await require_credit_consumption(principal)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id, with_for_update=True)
        if task is None or task.user_id != principal.user_id:
            raise errors.not_found()
        if action == "pause":
            await tasks.pause(session, task)
        elif action == "resume":
            try:
                await tasks.resume(session, task, now=datetime.now(UTC))
            except tasks.TaskValidationError as error:
                raise _refused(error) from error
        else:
            await tasks.cancel(session, task)
        return _task_response(runtime, task)


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Cancel a task")
async def delete_task(
    request: Request, principal: PrincipalBeforeConsentDep, task_id: uuid.UUID
) -> None:
    """Cancel the caller's own task (§14.1), under the row lock an edit, a pause and a resume
    take (`update_task`, `patch_task`). Open before consent (§5.7)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id, with_for_update=True)
        if task is None or task.user_id != principal.user_id:
            raise errors.not_found()
        await tasks.cancel(session, task)


@router.get("/tasks/{task_id}/runs", summary="A task's run history")
async def list_task_runs(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    task_id: uuid.UUID,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> list[TaskRunResponse]:
    """The task's occurrences that have run or are running, newest first, cursor-paginated by
    `(scheduled_instant, id)` (frontend-driven enhancement, 2026-12-09).

    **The one occurrence booked and not yet started is not history**, and is left out: nothing
    has happened to it, and the task's own `next_run_at` already says when it is due. An
    occurrence under way (`started_at` set) is listed, `running`. Walked over
    `uq_task_runs_task_id_scheduled_instant`, unique per task, so the instant alone orders a
    task's runs and `id` only completes the cursor's shape."""
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        if task is None or task.user_id != principal.user_id:
            raise errors.not_found()
        found = await session.execute(
            select(TaskRun)
            .where(
                TaskRun.task_id == task_id,
                or_(TaskRun.status != TaskRunStatus.RUNNING, TaskRun.started_at.is_not(None)),
                *pagination.after(TaskRun.scheduled_instant, TaskRun.id, position),
            )
            .order_by(TaskRun.scheduled_instant.desc(), TaskRun.id.desc())
            .limit(limit + 1)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
    page = pagination.paged(
        rows, limit, lambda run: pagination.Cursor(at=run.scheduled_instant, id=run.id)
    )
    pagination.announce(request, response, page.next)
    return [
        TaskRunResponse(
            id=run.id,
            scheduled_instant=run.scheduled_instant,
            started_at=run.started_at,
            finished_at=run.finished_at,
            status=run.status.value,
            result_ref=run.result_ref,
            surfaced=run.surfaced,
            failure_reason=run.failure_reason,
            failure_code=tasks.failure_of(run.failure_code),
            result_message_id=run.result_message_id,
            research_run_id=run.research_run_id,
            result_excerpt=run.result_excerpt,
            credits_settled=run.credits_settled,
        )
        for run in page.items
    ]


@router.get("/capabilities/tasks", summary="What a student can see before creating a task")
async def read_task_capabilities(request: Request, principal: PrincipalDep) -> TaskCapabilities:
    """The task limit, how much of it the caller holds, and what one monitoring check can cost
    (frontend-driven enhancement, 2026-12-09) — so a client can say "you have room for three more"
    and name a monitoring task's cost before the student commits to one (§18.8).

    Authenticated but not tier-gated, as `GET /v1/capabilities/attachments` is: the figures are
    the same for every plan, and whether the plan includes tasks is `GET /v1/capabilities`'
    entitlement, which this does not repeat."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        standing = await tasks.standing_count(session, principal.user_id)
    return TaskCapabilities(
        max_standing=runtime.settings.agent_tasks_max_per_user,
        standing=standing,
        monitoring_check_credits=_monitoring_check_credits(runtime),
    )


def _monitoring_check_credits(runtime: AgentRuntime) -> Decimal:
    """The most one check of a monitoring task costs.

    A check reads its page down the fetch ladder (`monitoring.check`), so a page a plain
    request can read costs nothing, and the figure quoted is the ceiling for one that needs
    the hosted rung — a standing charge names its cost before it is committed (§18.8), and the
    honest name for a cost that varies with the page is its bound. A deployment with no priced
    hosted fetch can still check the pages the cheap rung reads, and promises exactly that:
    nothing.
    """
    now = datetime.now(UTC)
    if not runtime.knowledge.firecrawl.is_configured or not runtime.credits.prices_vendor(
        Vendor.FIRECRAWL, now
    ):
        return Decimal(0)
    return runtime.credits.vendor_credits(Vendor.FIRECRAWL, 1, now)


def _check_credits(runtime: AgentRuntime, task: ScheduledTask) -> Decimal | None:
    """What one check of `task` can cost (`_monitoring_check_credits`), or `None` for a task
    that is not monitoring and so makes no check."""
    if task.kind is not TaskKind.RECURRING_MONITORING:
        return None
    return _monitoring_check_credits(runtime)


def _task_response(runtime: AgentRuntime, task: ScheduledTask) -> TaskResponse:
    return TaskResponse(
        id=task.id,
        kind=task.kind,
        instruction=task.instruction,
        status=task.status,
        thread_id=task.thread_id,
        course_id=task.course_id,
        schedule_kind=task.schedule_kind,
        timezone=task.timezone,
        rrule=task.rrule,
        next_run_at=task.next_run_at,
        upcoming_runs=tasks.upcoming_runs(task, now=datetime.now(UTC)),
        deadline_at=task.deadline_at,
        prepare_before_minutes=task.prepare_before_minutes,
        monitoring_target_url=task.monitoring_target_url,
        skills=tuple(task.skills),
        consecutive_failures=task.consecutive_failures,
        check_credits=_check_credits(runtime, task),
        created_at=task.created_at,
        last_run_at=task.last_run_at,
    )


# --------------------------------------------------------------------------- skills ---


@router.get("/skills", summary="Eulen's skill library")
async def list_skills(response: Response, principal: PrincipalDep) -> SkillLibraryResponse:
    """Every skill Eulen offers, by category, in the student's own language (§15.6).

    The same on every plan: the library is Eulen's, and no plan holds back any of it (founder
    decision 2026-11-12). What a client builds its menus, its chips and its slash commands from —
    each skill's `id` is the command. Names and descriptions only: a skill's instruction is
    Eulen's and never leaves the backend.

    Every name and description is authored in both languages (`LocalisedText`), so the body is
    wholly in the account's language, which `Content-Language` names.
    """
    language = principal.user.preferred_language
    content_language.mark(response.headers, [language])
    return SkillLibraryResponse(
        categories=[
            SkillCategoryResponse(
                id=category.id,
                name=category.name.resolve(language),
                chat_only=category.chat_only,
                skills=[
                    SkillResponse(
                        id=skill.id,
                        name=skill.name.resolve(language),
                        description=skill.description.resolve(language),
                    )
                    for skill in skill_library.members(category.id)
                ],
            )
            for category in skill_library.CATEGORIES
        ]
    )


@router.post("/skills/match", summary="The skills a draft names")
async def match_skills(principal: PrincipalDep, body: SkillMatchRequest) -> SkillMatchResponse:
    """The skills what a student has typed so far asks for by name, so a composer can offer to
    attach them before the message is sent (§15.6).

    Deterministic and free — no model call, nothing stored, nothing charged — so a client may ask
    on every pause in typing. At most one per category, in the order the student named them; what
    the student then attaches is theirs to decide, and Eulen's own judgement of the sent message is
    the router's.

    A draft may be as long as a chat message may be. A long one is read at its opening and its
    closing (`services.skills.match`), where a student says what they want done, so the answer
    costs the same however much was pasted between them.
    """
    del principal  # Authenticated like every `/v1` read; the answer depends on the text alone.
    return SkillMatchResponse(skills=skill_library.identifiers(skill_library.match(body.text)))


# ---------------------------------------------------------------------- study groups ---


def _participating(principal: Principal) -> None:
    """§16.5's live gate for taking part in a group: a member who has dropped to Idle is
    suspended — refused with the entitlement error naming the requirement — and restored
    by re-upgrading, with nothing about their membership stored or changed (§32.58).

    Only what takes part in a group is gated: reading it, sharing into it, reporting in
    it — and inviting into it, which `study_groups.create_invite` gates itself. What only
    ever takes something away — leaving, removing, unsharing, deleting, resolving a report
    — never is, because a suspended owner must still be able to moderate and a suspended
    member must still be able to leave.
    """
    if not principal.entitlements.capabilities.study_group_membership:
        raise errors.not_entitled()


async def _group_of(session: AsyncSession, group_id: uuid.UUID, principal: Principal) -> StudyGroup:
    """The live group, if the caller is in it — or `not_found`, identically for a group that
    does not exist, one its owner deleted, and one the caller is not in (invite-only, no
    discovery: founder, 2026-08-21)."""
    group = await study_groups.live_group(session, group_id)
    if group is None or await study_groups.membership(session, group.id, principal.user_id) is None:
        raise errors.not_found()
    return group


def _group_response(listing: study_groups.GroupListing) -> StudyGroupResponse:
    return StudyGroupResponse(
        id=listing.group.id,
        name=listing.group.name,
        owner_user_id=listing.group.owner_user_id,
        role=listing.role,
        open_reports=listing.open_reports,
        members_may_steer_others=listing.group.members_may_steer_others,
    )


def _member_response(
    member: StudyGroupMember,
    display_name: str | None,
    picture: ProfilePicture | None,
    shown: presence.Shown,
) -> MemberResponse:
    return MemberResponse(
        group_id=member.group_id,
        user_id=member.user_id,
        role=member.role,
        display_name=display_name,
        picture=PictureResponse(id=picture.id) if picture is not None else None,
        presence=PresenceResponse(state=shown.state, version=shown.version),
    )


async def _people(
    runtime: AgentRuntime, session: AsyncSession, user_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, ProfilePicture], dict[uuid.UUID, presence.Shown]]:
    """The pictures and presence of `user_ids`, for a response that shows them (§16.6)."""
    shown_pictures = await account_pictures.shown(session, user_ids)
    shown_presence = await runtime.presence.shown(user_ids) if runtime.presence is not None else {}
    return shown_pictures, shown_presence


def _presence_of(shown: dict[uuid.UUID, presence.Shown], user_id: uuid.UUID) -> presence.Shown:
    return shown.get(user_id, presence.Shown(presence.PresenceState.OFFLINE, 0))


def _report_response(listing: study_groups.ReportListing) -> ReportResponse:
    report = listing.report
    return ReportResponse(
        id=report.id,
        group_id=report.group_id,
        thread_id=listing.thread_id,
        message_id=report.message_id,
        reporter_user_id=report.reporter_user_id,
        reported_user_id=report.reported_user_id,
        note=report.note,
        message_text=listing.message_text,
        thread_title=listing.thread_title,
        resolution=shown(report.resolution),
        unknown_resolution=unknown_label(report.resolution),
        resolved_at=report.resolved_at,
        created_at=report.created_at,
    )


@router.post("/study-groups", summary="Create a study group")
async def create_group(
    request: Request, principal: ConsumingPrincipalDep, body: StudyGroupRequest
) -> StudyGroupResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await study_groups.create_group(
            session,
            owner=principal.user,
            subscription=principal.entitlements.subscription,
            name=body.name,
            max_owned=runtime.settings.study_group_max_owned,
        )
        return _group_response(
            study_groups.GroupListing(group=group, role=GroupRole.OWNER, open_reports=0)
        )


async def _publish_turns(runtime: AgentRuntime, thread_ids: list[uuid.UUID]) -> None:
    """Tell everyone watching the threads a departure touched that their queues changed —
    what the departing participants had waiting is gone (§7.9). After the commit, so no
    watcher is told of a change that then rolled back."""
    for thread_id in thread_ids:
        await conductor.publish_turns(runtime.database, runtime.activity, thread_id)


@router.patch("/study-groups/{group_id}", summary="Change a group's settings (owner)")
async def update_group(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, body: StudyGroupPatch
) -> StudyGroupResponse:
    """The owner's settings: the group's name, and whether participants may stop or steer
    each other's running turns (§7.9) — off by default, and binding the owner too. Either or
    both; a field left out is left as it is."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            await study_groups.update_group(
                session,
                group,
                requesting_user_id=principal.user_id,
                name=body.name,
                members_may_steer_others=body.members_may_steer_others,
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        [listing] = [
            listing
            for listing in await study_groups.groups_of(session, principal.user_id)
            if listing.group.id == group.id
        ]
        return _group_response(listing)


@router.get("/study-groups", summary="The groups this student belongs to")
async def list_groups(request: Request, principal: PrincipalDep) -> list[StudyGroupResponse]:
    """Every live group the caller is a member of, with their role in each (§16.5).

    Not gated on the plan: a suspended member's groups are paused, not gone (§19.5), and
    this list is where they see what re-upgrading restores and where they leave one.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        listings = await study_groups.groups_of(session, principal.user_id)
        return [_group_response(listing) for listing in listings]


@router.delete(
    "/study-groups/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a study group",
)
async def delete_group(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID
) -> None:
    """The owner's "delete" (§16.5). Every thread shared through the group becomes private
    to its creator again; memberships, invites and reports are retained, not destroyed.

    Idempotent for the owner — a retried delete answers as the first did — so this reads
    the group whether or not it is already deleted, where every other route reads only a
    live one.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await session.get(StudyGroup, group_id)
        if (
            group is None
            or await study_groups.membership(session, group.id, principal.user_id) is None
        ):
            raise errors.not_found()
        members = await _member_ids(session, group.id)
        try:
            affected = await study_groups.delete_group(
                session, group, requesting_user_id=principal.user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
    await _publish_turns(runtime, affected)
    await _presence_service(runtime).refresh(members)


@router.post("/study-groups/{group_id}/invites", summary="Create an invite")
async def create_invite(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, body: InviteRequest
) -> InviteResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            token, expires_at = await study_groups.create_invite(
                session,
                group,
                requesting_user_id=principal.user_id,
                subscription=principal.entitlements.subscription,
                role=body.role,
                ttl_hours=runtime.settings.study_group_invite_ttl_hours,
                max_members=runtime.settings.study_group_max_members,
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        except study_groups.InviteInvalidError as error:
            # An invite for the `owner` role: ownership has no succession (§16.5), so the
            # request is well-typed and cannot be honoured — a validation refusal, not a 500.
            raise errors.invalid_scope(str(error)) from error
        return InviteResponse(token=token, expires_at=expires_at)


@router.get("/study-groups/{group_id}/invites", summary="A group's open invites (owner)")
async def list_invites(
    request: Request, principal: PrincipalDep, group_id: uuid.UUID
) -> list[OpenInviteResponse]:
    """The invites still able to admit someone — the seats the owner has spoken for. The
    token is never here: it was shown once, when the invite was created."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            invites = await study_groups.open_invites(
                session, group, requesting_user_id=principal.user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        return [
            OpenInviteResponse(
                id=invite.id,
                role=invite.role,
                created_at=invite.created_at,
                expires_at=invite.expires_at,
            )
            for invite in invites
        ]


@router.delete(
    "/study-groups/{group_id}/invites/{invite_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke an invite (owner)",
)
async def revoke_invite(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, invite_id: uuid.UUID
) -> None:
    """Withdraw an invite nobody has redeemed, so it stops working now rather than at its
    expiry and stops holding a seat. Idempotent. An invite already redeemed cannot be
    withdrawn: removing the member it admitted is the remedy."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            await study_groups.revoke_invite(
                session, group, invite_id, requesting_user_id=principal.user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        except study_groups.GroupConflictError as error:
            raise errors.invalid_scope(str(error)) from error


@router.post("/study-groups/invites/preview", summary="See what an invite is to, before joining")
async def preview_invite(
    request: Request, principal: PrincipalDep, body: InvitePreviewRequest
) -> InvitePreviewResponse:
    """The group an invite admits its holder into — its name, its owner's name, how many
    are in it — at which role and until when, and whether the caller is in it already
    (§16.5). Nothing is redeemed, locked or written.

    **Not gated on the plan, and not on a verified email**: an Idle student holding an
    invite sees what it is, and joining is where they are told it needs a plan. Every way a
    token can be wrong answers `not_found`, exactly as joining does.

    **Limited as every `/v1` read is, and no further.** §19.6's activation key carries a
    limiter of its own because it is typed by hand from a short alphabet; an invite token is
    `study_groups.TOKEN_BYTES` of randomness that nobody types, so the per-account limit every
    authenticated request already passes is the whole of what guessing one would face, and is
    more than enough. The token travels in the body, never the URL, so it stays out of logs.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        try:
            preview = await study_groups.preview_invite(
                session, token=body.token, user_id=principal.user_id
            )
        except study_groups.InviteInvalidError as error:
            raise errors.not_found() from error
        return InvitePreviewResponse(
            group_name=preview.group.name,
            owner_display_name=preview.owner_display_name,
            role=preview.invite.role,
            expires_at=preview.invite.expires_at,
            member_count=preview.member_count,
            already_member=preview.already_member,
        )


@router.post("/study-groups/join", summary="Redeem an invite")
async def join_group(
    request: Request, principal: ConsumingPrincipalDep, body: RedeemInviteRequest
) -> MemberResponse:
    """Join the group an invite admits the caller into, at the invite's role (§16.5).

    `not_found` for every way the token can be wrong; `not_entitled` for an Idle student;
    `already_member` (`409`), naming the group, for a student already in it — and then
    nothing is redeemed."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        try:
            member = await study_groups.redeem_invite(
                session,
                token=body.token,
                user=principal.user,
                subscription=principal.entitlements.subscription,
            )
        except study_groups.InviteInvalidError as error:
            raise errors.not_found() from error
        members = await _member_ids(session, member.group_id)
        shown_pictures, shown_presence = await _people(runtime, session, [principal.user_id])
        response = _member_response(
            member,
            principal.user.display_name,
            shown_pictures.get(principal.user_id),
            _presence_of(shown_presence, principal.user_id),
        )
    # The newcomer and everyone already there may now see each other.
    await _presence_service(runtime).refresh(members)
    return response


@router.get("/study-groups/{group_id}/members", summary="List a group's members")
async def list_members(
    request: Request, principal: PrincipalDep, group_id: uuid.UUID
) -> list[MemberResponse]:
    """Who is in the group, at which role, under which name — §16.5's "visible
    permissions", and what a shared thread's authors are rendered by — with each member's picture
    and presence (§16.6)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        found = await study_groups.members_of(session, group.id)
        shown_pictures, shown_presence = await _people(
            runtime, session, [member.user_id for member, _ in found]
        )
        return [
            _member_response(
                member,
                name,
                shown_pictures.get(member.user_id),
                _presence_of(shown_presence, member.user_id),
            )
            for member, name in found
        ]


@router.delete(
    "/study-groups/{group_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a member, or leave",
)
async def remove_member(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """The owner removes a member (§16.5's report → removal); any other member names
    themselves to leave. Either way their shared threads become private again."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        members = await _member_ids(session, group.id)
        try:
            affected = await study_groups.remove_member(
                session, group, requesting_user_id=principal.user_id, target_user_id=user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        except study_groups.GroupConflictError as error:
            raise errors.invalid_scope(str(error)) from error
    # The one who left and those who stayed may no longer see each other.
    await _presence_service(runtime).refresh(members)
    await _publish_turns(runtime, affected)


@router.get("/study-groups/{group_id}/threads", summary="A group's shared threads")
async def list_group_threads(
    request: Request,
    principal: PrincipalDep,
    group_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = THREAD_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> GroupThreadPage:
    """The threads shared through this group, newest first, cursor-paginated (§26.3)."""
    after = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        threads = await chat_service.shared_threads(session, group.id, limit=limit + 1, after=after)
        page = pagination.paged(
            threads, limit, lambda thread: pagination.Cursor(at=thread.created_at, id=thread.id)
        )
        return GroupThreadPage(
            threads=tuple(ThreadResponse.of(thread) for thread in page.items),
            next_cursor=page.next.encode() if page.next is not None else None,
        )


@router.put("/study-groups/{group_id}/threads/{thread_id}", summary="Share a thread")
async def share_thread(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, thread_id: uuid.UUID
) -> ThreadResponse:
    """Share one of the caller's own threads through the group (§16.5). Idempotent.

    Everything already in the thread becomes readable to every member, and from here any
    `contributor` or the owner may post in it. Only its creator may share it, and only as
    a `contributor` or the owner.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        thread = await chat_service.thread_for(session, thread_id, principal.user_id)
        if thread is None:
            raise errors.not_found()
        try:
            shared = await study_groups.share_thread(
                session, group, thread, user_id=principal.user_id
            )
        except study_groups.ReadOnlyMemberError as error:
            raise errors.read_only() from error
        except study_groups.GroupConflictError as error:
            raise errors.invalid_scope(str(error)) from error
        return ThreadResponse.of(shared)


@router.delete(
    "/study-groups/{group_id}/threads/{thread_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Unshare a thread",
)
async def unshare_thread(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, thread_id: uuid.UUID
) -> None:
    """Make a thread shared through this group private again — its creator's call, or the
    owner's (§16.5). Its messages stay where they are, readable by its creator alone."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        thread = await chat_service.thread_for_participant(session, thread_id, principal.user_id)
        if thread is None:
            raise errors.not_found()
        try:
            await study_groups.unshare_thread(session, group, thread, user_id=principal.user_id)
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
    await _publish_turns(runtime, [thread_id])


def _card_sets(runtime: AgentRuntime) -> study_groups.GroupCardSets:
    if runtime.card_sets is None:  # pragma: no cover — wiring defect
        raise RuntimeError("The application was assembled without the card sets groups share.")
    return runtime.card_sets


async def _group_card_sets(
    session: AsyncSession,
    card_sets: study_groups.GroupCardSets,
    shared: Sequence[StudyGroupCardSet],
) -> tuple[GroupCardSetResponse, ...]:
    described = await card_sets.described(session, [row.card_set_id for row in shared])
    return tuple(
        GroupCardSetResponse(
            card_set_id=row.card_set_id,
            title=about.title,
            kind=about.kind,
            card_count=about.card_count,
            shared_by_user_id=row.shared_by,
            shared_at=row.created_at,
        )
        for row in shared
        # A set its owner deleted between the two reads is gone from the group too.
        if (about := described.get(row.card_set_id)) is not None
    )


@router.get("/study-groups/{group_id}/card-sets", summary="A group's shared card sets")
async def list_group_card_sets(
    request: Request,
    principal: PrincipalDep,
    group_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = THREAD_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> GroupCardSetPage:
    """The card sets shared with this group, the latest first, cursor-paginated (§16.5.2)."""
    after = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        shared = await study_groups.shared_card_sets(
            session, group.id, limit=limit + 1, after=after
        )
        page = pagination.paged(
            shared, limit, lambda row: pagination.Cursor(at=row.created_at, id=row.card_set_id)
        )
        return GroupCardSetPage(
            card_sets=await _group_card_sets(session, _card_sets(runtime), page.items),
            next_cursor=page.next.encode() if page.next is not None else None,
        )


@router.put("/study-groups/{group_id}/card-sets/{card_set_id}", summary="Share a card set")
async def share_card_set(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, card_set_id: uuid.UUID
) -> GroupCardSetResponse:
    """Share one of the caller's own card sets with the group (§16.5.2). Idempotent.

    Every member may read its cards and take a copy of their own. Only its owner may share it, and
    only as a `contributor` or the group's owner.
    """
    runtime = runtime_of(request)
    card_sets = _card_sets(runtime)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        try:
            shared = await study_groups.share_card_set(
                session, group, card_set_id, user_id=principal.user_id, card_sets=card_sets
            )
        except study_groups.ReadOnlyMemberError as error:
            raise errors.read_only() from error
        [response] = await _group_card_sets(session, card_sets, [shared])
        return response


@router.delete(
    "/study-groups/{group_id}/card-sets/{card_set_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Stop sharing a card set",
)
async def unshare_card_set(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, card_set_id: uuid.UUID
) -> None:
    """Take a card set out of the group: its owner's call, or the group owner's. Copies members
    already took stay theirs."""
    async with runtime_of(request).database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            await study_groups.unshare_card_set(
                session, group, card_set_id, user_id=principal.user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error


@router.get(
    "/study-groups/{group_id}/card-sets/{card_set_id}/cards", summary="A shared card set's cards"
)
async def list_group_cards(
    request: Request, principal: PrincipalDep, group_id: uuid.UUID, card_set_id: uuid.UUID
) -> list[GroupCardResponse]:
    """The cards of a set shared with the group, in order, for any member to look through."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        await study_groups.shared_card_set(session, group.id, card_set_id)
        found = await _card_sets(runtime).cards(session, card_set_id)
        return [GroupCardResponse.model_validate(card) for card in found]


@router.post(
    "/study-groups/{group_id}/card-sets/{card_set_id}/copy",
    status_code=status.HTTP_201_CREATED,
    summary="Copy a shared card set to one's own",
)
async def copy_group_card_set(
    request: Request,
    principal: ConsumingPrincipalDep,
    group_id: uuid.UUID,
    card_set_id: uuid.UUID,
    idempotency_key: IdempotencyKey = None,
) -> CopiedCardSetResponse:
    """Take a copy of a shared set to study (§16.5.2): any member may, a `reader` included, since it
    adds nothing to the group. The copy is the caller's own from then on, with its own schedule, and
    follows neither the original's changes nor its removal. A repeat under one `Idempotency-Key` is
    the same copy."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        await study_groups.shared_card_set(session, group.id, card_set_id)
        copied = await _card_sets(runtime).copy(
            session,
            card_set_id,
            new_owner_user_id=principal.user_id,
            idempotency_key=idempotency_key,
        )
    return CopiedCardSetResponse(card_set_id=copied)


@router.get("/card-sets/{card_set_id}/study-groups", summary="The groups a card set is shared with")
async def list_groups_of_card_set(
    request: Request, principal: PrincipalDep, card_set_id: uuid.UUID
) -> list[uuid.UUID]:
    """The groups the caller has shared this set of theirs with, for the choice of where to share it
    next. Empty for a set that is not theirs, which says nothing about whether it exists."""
    async with runtime_of(request).database.session() as session:
        return await study_groups.groups_of_card_set(session, principal.user_id, card_set_id)


@router.post("/study-groups/{group_id}/reports", summary="Report a message to the group's owner")
async def report_message(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, body: ReportRequest
) -> ReportResponse:
    """§16.5's report: a member flags someone else's message in one of the group's shared
    threads, and the owner decides. Reporting the same message twice files one report."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        try:
            filed = await study_groups.report(
                session,
                group,
                reporter_user_id=principal.user_id,
                message_id=body.message_id,
                note=body.note or None,
                entitled=principal.entitlements.capabilities.study_group_membership,
            )
        except study_groups.GroupConflictError as error:
            raise errors.invalid_scope(str(error)) from error
        return _report_response(filed)


@router.get("/study-groups/{group_id}/reports", summary="A group's reports (owner)")
async def list_reports(
    request: Request, principal: PrincipalDep, group_id: uuid.UUID
) -> list[ReportResponse]:
    """Every report filed in the group, newest first, each with the reported message's words
    and its thread's title where the owner may read them now — so a report is judged where
    it is read. Not gated on the plan: a suspended owner still moderates (§16.5), and is
    shown no more of a shared thread here than the thread read would show them."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            listings = await study_groups.reports_of(
                session,
                group,
                requesting_user_id=principal.user_id,
                entitled=principal.entitlements.capabilities.study_group_membership,
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        return [_report_response(listing) for listing in listings]


@router.post(
    "/study-groups/{group_id}/reports/{report_id}/dismiss",
    summary="Dismiss a report (owner)",
)
async def dismiss_report(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, report_id: uuid.UUID
) -> ReportResponse:
    """The owner keeps the reported member. Removing them instead is
    `DELETE /v1/study-groups/{id}/members/{user_id}`, which closes the report itself."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            listing = await study_groups.dismiss_report(
                session,
                group,
                report_id,
                requesting_user_id=principal.user_id,
                entitled=principal.entitlements.capabilities.study_group_membership,
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        return _report_response(listing)


__all__ = ["router"]


# ------------------------------------------------------------------ people (§16.6) ---


@router.get(
    "/pictures/{picture_id}",
    summary="A profile picture",
    response_class=Response,
    responses={
        200: {"content": {account_pictures.MEDIA_TYPE: {}}},
        304: {"description": "The copy named by `If-None-Match` is still good."},
    },
)
async def picture(
    request: Request,
    principal: PrincipalDep,
    picture_id: uuid.UUID,
    size: Annotated[int, Query()] = account_pictures.PICTURE_SIZES[0],
) -> Response:
    """One size of a profile picture, as WebP (§16.6): to its owner, and to the people who share a
    live study group with them while the viewer's plan includes study groups (§16.5's live gate).

    Fetched with the bearer token like every other read, so it reaches a page as a `blob:` the
    client made — the client's content policy admits no other image source. Anyone the picture is
    not for is answered `not_found`, exactly as for an id that names nothing.

    **Kept, but asked about every time** (`private, no-cache` with an `ETag`): the id names these
    pixels for good, so a copy is never stale, but a picture can stop being this viewer's to see —
    removed by its owner or an operator, or the viewer no longer sharing a group — and a copy
    served without asking would go on showing it. A revalidation costs the authorization check
    and answers `304` with no body; once the picture is gone, or not this viewer's, it is
    `not_found` like any other request.
    """
    if size not in account_pictures.PICTURE_SIZES:
        raise errors.not_found()
    runtime = runtime_of(request)
    if runtime.storage is None or not runtime.storage.is_configured():
        raise errors.pictures_unavailable()
    participating = principal.entitlements.capabilities.study_group_membership
    async with runtime.database.session() as session:
        owner = await account_pictures.owner_of(session, picture_id)
        if owner is None or not await group_pictures.may_see(
            session, viewer=principal.user_id, owner=owner, participating=participating
        ):
            raise errors.not_found()
    tag = f'"{picture_id}-{size}"'
    cache_headers = {"Cache-Control": "private, no-cache", "ETag": tag}
    if tag in _entity_tags(request.headers.get("If-None-Match")):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=cache_headers)
    try:
        data = await account_pictures.read(runtime.storage, picture_id, size)
    except account_pictures.PictureStorageError as error:
        logger.warning("A profile picture could not be read", exc_info=True)
        raise errors.pictures_unavailable() from error
    return Response(
        content=data,
        media_type=account_pictures.MEDIA_TYPE,
        headers=cache_headers,
    )


def _entity_tags(header: str | None) -> set[str]:
    """The tags an `If-None-Match` names (RFC 9110 §13.1.2), weak ones compared as strong: a
    picture's tag names its exact bytes, so either form means the client holds them."""
    if header is None:
        return set()
    return {tag.strip().removeprefix("W/") for tag in header.split(",") if tag.strip()}


async def _member_ids(session: AsyncSession, group_id: uuid.UUID) -> list[uuid.UUID]:
    """Everyone in the group now: whose presence streams a membership change must refresh."""
    return [member.user_id for member, _ in await study_groups.members_of(session, group_id)]


def _presence_service(runtime: AgentRuntime) -> presence.PresenceService:
    if runtime.presence is None:  # pragma: no cover — every API process builds it
        raise RuntimeError("The agent runtime carries no presence service.")
    return runtime.presence


def _snapshot_response(snapshot: dict[str, Any]) -> PresenceSnapshotResponse:
    return PresenceSnapshotResponse(
        mode=snapshot["mode"],
        people=[PersonPresenceResponse(**person) for person in snapshot["people"]],
        activity_interval_seconds=int(presence.ACTIVITY_EVERY.total_seconds()),
    )


@router.get("/presence", summary="The presence of everyone you study with")
async def presence_snapshot(request: Request, principal: PrincipalDep) -> PresenceSnapshotResponse:
    """Everyone the caller may see, as last shown, and the caller's own mode (§16.6): their own
    presence, and while their plan includes study groups, that of everyone they share a live group
    with. `GET /v1/presence/stream` begins with the same snapshot and then follows every change."""
    service = _presence_service(runtime_of(request))
    snapshot = await service.snapshot(
        principal.user_id,
        principal.user.presence_mode,
        participating=principal.entitlements.capabilities.study_group_membership,
    )
    return _snapshot_response(snapshot)


@router.get("/presence/stream", summary="Presence, live (SSE)", response_class=EventStreamResponse)
async def presence_stream(
    request: Request,
    principal: PrincipalDep,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> EventStreamResponse:
    """§16.6's presence channel: while it is open, the caller is present; and it carries every
    change to the presence of everyone the caller may see.

    **Resumable.** Without `Last-Event-ID`, or with one the server can no longer vouch for, the
    first event is a `presence_snapshot` of everyone the caller may see; with one it can, the
    stream begins with exactly what came after it. Either way every later change follows as a
    `presence` event, each with a `version` that only grows. Quiet stretches carry a keep-alive
    comment, every one of which also renews the caller's presence.

    **Several tabs and devices are several connections**, each its own presence; the caller is
    offline only when the last has been gone for the reconnect grace (`agent.presence`).
    """
    runtime = runtime_of(request)
    service = _presence_service(runtime)
    if runtime.hub is None:  # pragma: no cover — every API process has the hub
        raise RuntimeError("The agent runtime carries no stream hub.")
    hub = runtime.hub
    viewer = principal.user_id
    mode = principal.user.presence_mode
    participating = principal.entitlements.capabilities.study_group_membership
    connection = uuid.uuid4().hex

    async def standing() -> tuple[PresenceMode, bool] | None:
        """The viewer's stored mode, and whether their plan includes study groups, as of now; or
        `None` once the account is gone. Read again while the stream is open, so a plan that
        changes, or a mode chosen elsewhere, reaches a stream that outlives its request."""
        async with runtime.database.session() as session:
            found = await session.execute(
                select(
                    User.presence_mode, User.deleted_at, User.suspended_at, User.closed_at
                ).where(User.id == viewer)
            )
            row = found.one_or_none()
            if row is None or (row.deleted_at or row.suspended_at or row.closed_at) is not None:
                return None
            subscription = await resolve_subscription(session, viewer)
        return (
            PresenceMode(row.presence_mode),
            entitlements_for(subscription).study_group_membership,
        )

    async def snapshot(after: str | None) -> str:
        taken = await service.snapshot(viewer, mode, participating=participating)
        return presence.snapshot_event(
            _snapshot_response(taken).model_dump(mode="json"), after=after
        ).sse()

    async def frames() -> AsyncGenerator[str]:
        nonlocal mode, participating
        try:
            # Joined inside the body, and inside the `try` whose end is the `leave`: a response that
            # never starts streaming takes no lease, and one cut off while joining gives its up.
            await service.join(viewer, connection, mode)
            renewed = checked = time.monotonic()
            # A plan that changed since this viewer's streams last looked decides what they may
            # see differently: such a stream starts from a snapshot, never from a resume.
            changed = await service.note_participating(viewer, participating)
            cursor = resume_cursor(last_event_id)
            resumable = not changed and await service.resumable(viewer, cursor)
            after = cursor if resumable else None
            if after is None:
                after = await service.latest(viewer)
                yield await snapshot(after)
            events = hub.follow(presence.inbox_key(viewer), after=after)
            try:
                async for event in events:
                    now = time.monotonic()
                    if now - renewed >= presence.RENEW_EVERY.total_seconds():
                        renewed = now
                        if not await service.renew(viewer, connection):
                            # Redis lost the mode mirror: refilled from the row, never from what
                            # this stream knew when it opened.
                            current = await standing()
                            await service.fill_mode(
                                viewer, PresenceMode.INVISIBLE if current is None else current[0]
                            )
                    if now - checked >= presence.AUDIENCE_RECHECK.total_seconds():
                        checked = now
                        current = await standing()
                        if current is None:
                            return
                        mode, now_participating = current
                        if now_participating != participating:
                            participating = now_participating
                            await service.note_participating(viewer, participating)
                            yield await snapshot(None)
                    if event is None:
                        yield KEEP_ALIVE
                        continue
                    if event.kind is EventKind.PRESENCE_REFRESH:
                        # Who this viewer may see has changed: a fresh picture, current as of
                        # the marker, so a reconnect after it resumes from here.
                        current = await standing()
                        if current is None:
                            return
                        mode, participating = current
                        checked = now
                        yield await snapshot(event.id)
                        continue
                    # A viewer whose plan has paused study groups sees only themselves (§16.5).
                    if not participating and event.data.get("user_id") != str(viewer):
                        continue
                    yield event.sse()
            finally:
                await events.aclose()
        finally:
            # Shielded: a client that disconnects cancels this body, and the leave must still
            # run, or the session holds the student present for its whole lease, not the grace.
            await asyncio.shield(service.leave(viewer, connection))

    return EventStreamResponse(ended_when_unreadable(frames()), headers=SSE_HEADERS)


@router.post(
    "/presence/activity",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Report that the student is active",
)
async def presence_activity(request: Request, principal: PrincipalDep) -> Response:
    """§16.6: the student did something in one of their sessions — typed, pointed, scrolled, came
    back to the page. Keeps them online rather than away. A client sends it at most once per
    `activity_interval_seconds` while the student is active, and never on a timer alone: activity
    is what the student does, not what the page does."""
    await _presence_service(runtime_of(request)).touch(principal.user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/me/presence", summary="Choose how your presence is shown")
async def set_presence_mode(
    request: Request, principal: PrincipalDep, body: PresenceModeRequest
) -> OwnPresenceResponse:
    """§16.6: `automatic` (online or away, from what the student's sessions do), `busy` (busy
    while connected) or `invisible` (offline to everyone). Stored on the account, so it holds on
    every device and after every sign-in; every session of the student's is told at once, and the
    people they study with see the result. Idempotent."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        # Only this column: the row this request read when it authenticated may be older than
        # changes other requests have committed since.
        await session.execute(
            update(User).where(User.id == principal.user_id).values(presence_mode=body.mode)
        )
    mode, shown = await _presence_service(runtime).set_mode(principal.user_id)
    return OwnPresenceResponse(mode=mode, state=shown.state, version=shown.version)
