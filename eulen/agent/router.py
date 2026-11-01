"""Phase 10's `/v1` routes: Deep Research, Council, agent tasks, skills, study groups
(§26.2), plus the one internal skill-review endpoint (§15.4, §32.52).

**Every cost-incurring route takes `ConsumingPrincipalDep`** (§6.2), matching
`chat/router.py`'s own convention exactly.

**Deep Research and Council each reserve synchronously in the request path, then
dispatch the actual run to the `long_running` queue** — the reservation is the part
§18.5 requires to happen before any expensive work, and it is cheap; the research or
deliberation itself is what takes minutes and belongs on a worker (§24.1).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.dependencies import ConsumingPrincipalDep, Principal, PrincipalDep
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription
from eulen.agent import council, deep_research, runs, skills, study_groups, tasks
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
    Skill,
    SkillProvenance,
    SkillPublication,
    SkillPublicationStatus,
    SkillStatus,
    StudyGroup,
    StudyGroupMember,
    TaskKind,
    TaskRun,
)
from eulen.agent.runtime import AgentRuntime, runtime_of
from eulen.agent.schemas import (
    PREPARATION_LEAD_MINUTES,
    CouncilRequest,
    CouncilResponse,
    CouncilSessionSummary,
    CouncilTakeResponse,
    DeepResearchRequest,
    DeepResearchResponse,
    InviteRequest,
    InviteResponse,
    MemberResponse,
    OpenInviteResponse,
    PublicationDecisionRequest,
    RedeemInviteRequest,
    ReportRequest,
    ReportResponse,
    SkillDetailResponse,
    SkillPatch,
    SkillRequest,
    SkillResponse,
    StudyGroupPatch,
    StudyGroupRequest,
    StudyGroupResponse,
    TaskRequest,
    TaskResponse,
    TaskRunResponse,
)
from eulen.chat import conductor
from eulen.chat import service as chat_service
from eulen.chat.models import Message
from eulen.chat.router import MAX_PAGE_SIZE, THREAD_PAGE_SIZE
from eulen.chat.schemas import ThreadPage, ThreadResponse
from eulen.chat.streaming import (
    KEEP_ALIVE,
    SSE_HEADERS,
    SSE_MEDIA_TYPE,
    TERMINAL,
    Event,
    GenerationStream,
    done,
    error,
    stopped,
)
from eulen.data.engine import Database
from eulen.security.signed_requests import operator_signature
from eulen.services import pagination
from eulen.services.diagrams import inline_diagrams

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["agent"])
internal_router = APIRouter(prefix="/internal/v1/agent", tags=["internal"], include_in_schema=False)


# --------------------------------------------------------------------- Deep Research ---


@router.post("/threads/{thread_id}/deep-research", summary="Start a Deep Research run")
async def start_deep_research(
    request: Request,
    principal: ConsumingPrincipalDep,
    thread_id: uuid.UUID,
    body: DeepResearchRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> DeepResearchResponse:
    """§32.21: every tenant filter is application code, and this is the one for a
    thread — `chat_service.postable`, the same participant check `chat/router.py` sends a
    turn through, so a run can be pointed only at a thread the caller may post in.

    In a shared thread that is the creator and any `contributor` or owner of its group,
    and the run is entirely theirs (§16.5): it is gated and reserved against *their*
    entitlements and windows — a Mach participant cannot start an Escape-sized run in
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
        )
        run_id = run.id
    if not await _dispatch(runtime, RUN_DEEP_RESEARCH, run_id):
        await _abandon_deep_research(runtime, run_id, principal.entitlements.subscription)
        raise errors.provider_unavailable()
    return await _deep_research_response(runtime.database, run_id, principal.user_id)


@router.get("/deep-research/{run_id}", summary="Read a Deep Research run")
async def get_deep_research(
    request: Request, principal: PrincipalDep, run_id: uuid.UUID
) -> DeepResearchResponse:
    runtime = runtime_of(request)
    return await _deep_research_response(runtime.database, run_id, principal.user_id)


async def _deep_research_response(
    database: Database, run_id: uuid.UUID, user_id: uuid.UUID
) -> DeepResearchResponse:
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is None or run.user_id != user_id:
            raise errors.not_found()
        # Where the report is, which is where the run was asked for unless its student has
        # since lost access to that thread — then it is their own copy (§16.5.1).
        delivered = await session.get(Message, run.message_id) if run.message_id else None
        return DeepResearchResponse(
            id=run.id,
            thread_id=delivered.thread_id if delivered is not None else run.thread_id,
            status=run.status,
            query=run.query,
            batches_completed=run.batches_completed,
            confidence=run.confidence,
            stop_reason=run.stop_reason,
            message_id=run.message_id,
            started_at=run.started_at,
            finished_at=run.finished_at,
            cancel_requested=run.cancel_requested_at is not None
            and run.status in (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING),
        )


@router.post("/deep-research/{run_id}/cancel", summary="Cancel a Deep Research run")
async def cancel_deep_research(
    request: Request, principal: ConsumingPrincipalDep, run_id: uuid.UUID
) -> DeepResearchResponse:
    """First-class cancellation (§12.3), decided under the run's row lock.

    The request is recorded, and the worker that holds the run sees it before its next provider
    call, stops there, settles the hold against the work actually performed and delivers
    nothing. The delivery of a report and
    this request contend for the same lock, so exactly one of them wins: a Cancel that arrives
    first means no report, and one that arrives after the report was committed finds a
    finished run and changes nothing.

    **A run no worker is holding is closed here**, because nothing else will do it promptly:
    one still queued, or one whose worker died. Its hold is settled against what it performed
    (nothing, for a run that never started), so the whole reservation goes back (§18.5: a
    cancelled operation never leaves a student charged for work not done)."""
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


async def _follow_run(
    runtime: AgentRuntime,
    run_id: uuid.UUID,
    after: str | None,
    ending: Callable[[], Awaitable[Event | None]],
) -> AsyncIterator[str]:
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


@router.get("/deep-research/{run_id}/stream", summary="Follow a Deep Research run (SSE)")
async def follow_deep_research(
    request: Request,
    principal: PrincipalDep,
    run_id: uuid.UUID,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    """The run's progress as it happens — one event per finished round, then its ending —
    resumable with `Last-Event-ID`. Only the student who started the run; everyone who shares
    its thread sees the same progress on `GET /v1/threads/{id}/activity`."""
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

    return StreamingResponse(
        _follow_run(runtime, run_id, last_event_id, ending),
        media_type=SSE_MEDIA_TYPE,
        headers=SSE_HEADERS,
    )


async def _dispatch(runtime: AgentRuntime, job: str, target_id: uuid.UUID) -> bool:
    """Hand one reserved run to the long-running queue, and say whether it arrived.

    Unlike an attachment, a queued Deep Research run or Council session is **holding a
    reservation**. A run no worker will ever pick up is a student charged for work that never
    happens, so a request whose dispatch failed does not leave it pending the way an upload is
    — the caller closes the run and releases the reservation, and the student is told to try
    again. (A run a *scheduled task* launched is different: nobody is waiting on a response
    there, so it stays queued and the recovery sweep dispatches it.)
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
    """Return the whole of a reservation whose work never started (§18.5)."""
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
    """Close a run the broker never received, and give the reservation back.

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


@router.post("/council/sessions", summary="Start a Council deliberation")
async def start_council(
    request: Request,
    principal: ConsumingPrincipalDep,
    body: CouncilRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> CouncilResponse:
    if not entitlements_for(principal.entitlements.subscription).council:
        raise errors.not_entitled()
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        if body.thread_id is not None:
            # Ground a session in a conversation only where the caller may read it — the same
            # participant check a thread read passes, never a second, weaker path to a thread
            # (§32.21, §16.5). `readable` raises the typed refusal itself.
            await chat_service.readable(
                session,
                body.thread_id,
                principal.user_id,
                entitled=principal.entitlements.capabilities.study_group_membership,
            )
        session_row = await council.start(
            session,
            user=principal.user,
            subscription=principal.entitlements.subscription,
            question=body.question,
            credit_service=runtime.credits,
            client=runtime.client,
            thread_id=body.thread_id,
            idempotency_key=idempotency_key,
        )
        session_id = session_row.id
    if not await _dispatch(runtime, RUN_COUNCIL, session_id):
        await _abandon_council(runtime, session_id, principal.entitlements.subscription)
        raise errors.provider_unavailable()
    return await _council_response(
        runtime.database,
        session_id,
        principal.user_id,
        diagram_max_characters=runtime.settings.diagram_max_characters,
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


@router.get("/council/sessions", summary="List Council sessions")
async def list_council(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> list[CouncilSessionSummary]:
    """The caller's own deliberations, newest first, cursor-paginated (§13.2, §26.3).

    The list a student opens a past session from. A session's id reaches them through the start
    response or a `COUNCIL_READY` notification (`council.py`), and neither is a way to find one
    again — so before this the only index of their own questions was their memory of them.

    **Not gated on the Council entitlement.** §13.5 makes the *surface* Escape-exclusive and §19.5
    makes a downgraded student's access dormant rather than destructive — "nothing is lost" — and
    `GET /v1/council/sessions/{id}` already lets them read a session they posed. A list that
    answered `not entitled` to the student who asked the questions would be the one reading of
    Council that hides their own record from them, so the entitlement decides nothing here.

    **Empty is therefore an empty list, not a refusal.** §26.3's rule is that a client can tell
    "no data", "not entitled" and "an error" apart; where the entitlement never decides whether
    the caller may see their own rows, there is no second state to distinguish.

    Ordered by `(created_at, id)` descending — the existing
    `ix_council_sessions_user_id_created_at` index, with `id` breaking a tie the timestamp alone
    cannot, because a cursor has to fall between two rows and never through one
    (`services/pagination.py`). The next page, if there is one, is announced on the `Link` and
    `X-Next-Cursor` headers.
    """
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await session.execute(
            select(CouncilSession)
            .where(
                CouncilSession.user_id == principal.user_id,
                *pagination.after(CouncilSession.created_at, CouncilSession.id, position),
            )
            .order_by(CouncilSession.created_at.desc(), CouncilSession.id.desc())
            # One row more than the page asks for: the row that is not returned is what tells
            # the last page from one with more behind it.
            .limit(limit + 1)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
    page = pagination.paged(
        rows, limit, lambda row: pagination.Cursor(at=row.created_at, id=row.id)
    )
    pagination.announce(request, response, page.next)
    return [
        CouncilSessionSummary(
            id=row.id,
            question=row.question,
            status=row.status,
            created_at=row.created_at,
            finished_at=row.finished_at,
        )
        for row in page.items
    ]


@router.get("/council/sessions/{session_id}", summary="Read a Council session")
async def get_council(
    request: Request, principal: PrincipalDep, session_id: uuid.UUID
) -> CouncilResponse:
    runtime = runtime_of(request)
    return await _council_response(
        runtime.database,
        session_id,
        principal.user_id,
        diagram_max_characters=runtime.settings.diagram_max_characters,
    )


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
            question=found.question,
            status=found.status,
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
            cancel_requested=found.cancel_requested_at is not None
            and found.status in (CouncilStatus.QUEUED, CouncilStatus.RUNNING),
        )


@router.post("/council/sessions/{session_id}/cancel", summary="Cancel a Council deliberation")
async def cancel_council(
    request: Request, principal: ConsumingPrincipalDep, session_id: uuid.UUID
) -> CouncilResponse:
    """Cancel a deliberation, by the contract `cancel_deep_research` documents: the request is
    recorded under the row lock, the worker that holds the session stops before its next call
    and settles what it did, and a session no worker holds is closed here."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await session.get(CouncilSession, session_id, with_for_update=True)
        if found is None or found.user_id != principal.user_id:
            raise errors.not_found()
        closed = await council.request_cancel(
            runtime.credits, session, found, principal.entitlements.subscription
        )
    if closed:
        await runtime.stream.publish(
            str(session_id), stopped(message_id="", by=str(principal.user_id))
        )
    return await _council_response(
        runtime.database,
        session_id,
        principal.user_id,
        diagram_max_characters=runtime.settings.diagram_max_characters,
    )


@router.get("/council/sessions/{session_id}/stream", summary="Follow a Council deliberation (SSE)")
async def follow_council(
    request: Request,
    principal: PrincipalDep,
    session_id: uuid.UUID,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    """The deliberation's ending as it happens, resumable with `Last-Event-ID`."""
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
            return done(message_id=str(row.id))
        if row.status is CouncilStatus.CANCELLED:
            return stopped(message_id="", by=str(row.user_id))
        if row.status is CouncilStatus.FAILED:
            return error(errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
        return None

    return StreamingResponse(
        _follow_run(runtime, session_id, last_event_id, ending),
        media_type=SSE_MEDIA_TYPE,
        headers=SSE_HEADERS,
    )


# ---------------------------------------------------------------- agent tasks ---


@router.post("/tasks", summary="Create a standing agent task")
async def create_task(
    request: Request, principal: ConsumingPrincipalDep, body: TaskRequest
) -> TaskResponse:
    """Two ownership checks §32.21 requires before this ever reaches `tasks.create`:
    the thread a task hands off from must be the caller's own (the same lookup Deep
    Research's own start route uses), and a named skill must be one the caller could
    invoke in a turn right now — platform-provided or their own, active, and not dormant
    (§15.2, §15.5) — never another student's private skill. The same gate the task runs
    it through at every occurrence (`tasks._skill_body`)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        thread = await chat_service.thread_for(session, body.thread_id, principal.user_id)
        if thread is None:
            raise errors.not_found()
        if body.skill_id is not None:
            try:
                await skills.resolve_invocation(
                    session,
                    user_id=principal.user_id,
                    skill_id=body.skill_id,
                    subscription=principal.entitlements.subscription,
                )
            except skills.SkillNotInvocableError as error:
                raise errors.not_found() from error
        try:
            task = await tasks.create(
                session,
                user=principal.user,
                subscription=principal.entitlements.subscription,
                thread_id=thread.id,
                kind=body.kind,
                instruction=body.instruction,
                schedule_kind=body.schedule_kind,
                timezone_name=body.timezone,
                rrule=body.rrule,
                deadline_at=body.deadline_at,
                prepare_before_minutes=PREPARATION_LEAD_MINUTES[body.prepare_before],
                monitoring_target_url=body.monitoring_target_url,
                skill_id=body.skill_id,
                max_active=runtime.settings.agent_tasks_max_per_user,
            )
        except tasks.TaskValidationError as error:
            raise errors.invalid_scope(str(error)) from error
        return _task_response(runtime, task)


@router.get("/tasks", summary="List standing agent tasks")
async def list_tasks(request: Request, principal: PrincipalDep) -> list[TaskResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await session.execute(
            select(ScheduledTask)
            .where(ScheduledTask.user_id == principal.user_id)
            .order_by(ScheduledTask.created_at.desc())
        )
        return [_task_response(runtime, task) for task in found.scalars().all()]


@router.patch("/tasks/{task_id}", summary="Pause, resume, or cancel a task")
async def patch_task(
    request: Request,
    principal: ConsumingPrincipalDep,
    task_id: uuid.UUID,
    action: str = Query(pattern="^(pause|resume|cancel)$"),
) -> TaskResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        if task is None or task.user_id != principal.user_id:
            raise errors.not_found()
        if action == "pause":
            await tasks.pause(session, task)
        elif action == "resume":
            try:
                await tasks.resume(session, task, now=datetime.now(UTC))
            except tasks.TaskValidationError as error:
                raise errors.invalid_scope(str(error)) from error
        else:
            await tasks.cancel(session, task)
        return _task_response(runtime, task)


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Cancel a task")
async def delete_task(
    request: Request, principal: ConsumingPrincipalDep, task_id: uuid.UUID
) -> None:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        if task is None or task.user_id != principal.user_id:
            raise errors.not_found()
        await tasks.cancel(session, task)


@router.get("/tasks/{task_id}/runs", summary="A task's run history")
async def list_task_runs(
    request: Request, principal: PrincipalDep, task_id: uuid.UUID
) -> list[TaskRunResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        if task is None or task.user_id != principal.user_id:
            raise errors.not_found()
        found = await session.execute(
            select(TaskRun)
            .where(TaskRun.task_id == task_id)
            .order_by(TaskRun.scheduled_instant.desc())
        )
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
                credits_settled=run.credits_settled,
            )
            for run in found.scalars().all()
        ]


def _check_credits(runtime: AgentRuntime, task: ScheduledTask) -> Decimal | None:
    """The most one check of a monitoring task costs, or `None` for any other kind of task.

    A check reads its page down the fetch ladder (`monitoring.check`), so a page a plain
    request can read costs nothing, and the figure quoted is the ceiling for one that needs
    the hosted rung — a standing charge names its cost before it is committed (§18.8), and the
    honest name for a cost that varies with the page is its bound. A deployment with no priced
    hosted fetch can still check the pages the cheap rung reads, and promises exactly that:
    nothing.
    """
    if task.kind is not TaskKind.RECURRING_MONITORING:
        return None
    now = datetime.now(UTC)
    if not runtime.firecrawl.is_configured or not runtime.credits.prices_vendor(
        Vendor.FIRECRAWL, now
    ):
        return Decimal(0)
    return runtime.credits.vendor_credits(Vendor.FIRECRAWL, 1, now)


def _task_response(runtime: AgentRuntime, task: ScheduledTask) -> TaskResponse:
    return TaskResponse(
        id=task.id,
        kind=task.kind,
        instruction=task.instruction,
        status=task.status,
        schedule_kind=task.schedule_kind,
        timezone=task.timezone,
        rrule=task.rrule,
        next_run_at=task.next_run_at,
        deadline_at=task.deadline_at,
        prepare_before_minutes=task.prepare_before_minutes,
        consecutive_failures=task.consecutive_failures,
        check_credits=_check_credits(runtime, task),
    )


# --------------------------------------------------------------------------- skills ---


@router.get("/skills", summary="This student's catalog")
async def list_skills(request: Request, principal: PrincipalDep) -> list[SkillResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        entries = await skills.catalog_for(
            session,
            principal.user_id,
            subscription=principal.entitlements.subscription,
            # The management listing's own, larger cap — not the region-A catalog's, which
            # is a token-cost bound and had been quietly limiting what a student could see
            # of their own skills (§15.3).
            max_entries=runtime.settings.skill_list_max_entries,
        )
        return [_skill_response(entry, user_id=principal.user_id) for entry in entries]


@router.post("/skills", summary="Author a custom skill")
async def create_skill(
    request: Request, principal: ConsumingPrincipalDep, body: SkillRequest
) -> SkillResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        skill = await skills.create(
            session,
            user_id=principal.user_id,
            subscription=principal.entitlements.subscription,
            name=body.name,
            description=body.description,
            body=body.body,
            settings=runtime.settings,
        )
        return _skill_response(skill, user_id=principal.user_id)


@router.patch("/skills/{skill_id}", summary="Edit a custom skill")
async def patch_skill(
    request: Request, principal: ConsumingPrincipalDep, skill_id: uuid.UUID, body: SkillPatch
) -> SkillResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        skill = await session.get(Skill, skill_id)
        if skill is None or skill.owner_user_id != principal.user_id:
            raise errors.not_found()
        updated = await skills.update(
            session,
            skill,
            name=body.name,
            description=body.description,
            body=body.body,
            status=body.status,
            settings=runtime.settings,
        )
        return _skill_response(updated, user_id=principal.user_id)


@router.delete(
    "/skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a skill"
)
async def delete_skill(
    request: Request, principal: ConsumingPrincipalDep, skill_id: uuid.UUID
) -> None:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        skill = await session.get(Skill, skill_id)
        if skill is None or skill.owner_user_id != principal.user_id:
            raise errors.not_found()
        await _detach_dependents(session, skill.id)
        await session.delete(skill)


async def _detach_dependents(session: AsyncSession, skill_id: uuid.UUID) -> None:
    """Everything that names a skill by foreign key, let go before the skill goes (§15.4).

    Without this a skill anyone had adopted, published or attached to a task could never be
    deleted — every one of those rows holds a real constraint on `skills.id` (see
    `eulen/agent/models.py`) and the delete failed on it. Each dependent is let go the way
    §15 already says it relates to the original:

    - **An adopted copy keeps everything.** Adoption copied the body precisely so the author
      could never change an adopter's skill afterwards (§15.4), and deleting is the last
      such change; only the provenance pointer, which nothing reads, is cleared.
    - **A publication goes with its skill.** The community library lists skills, and a
      listing of one that no longer exists is not a listing.
    - **A task keeps running on its own instruction.** The skill it named is gone, so it
      runs as a task created without one would.
    """
    await session.execute(
        update(Skill)
        .where(Skill.adopted_from_skill_id == skill_id)
        .values(adopted_from_skill_id=None)
    )
    await session.execute(
        update(ScheduledTask).where(ScheduledTask.skill_id == skill_id).values(skill_id=None)
    )
    publications = await session.execute(
        select(SkillPublication).where(SkillPublication.skill_id == skill_id)
    )
    for publication in publications.scalars().all():
        await session.delete(publication)
    await session.flush()


@router.post("/skills/{skill_id}/publish", summary="Submit a skill for community review")
async def publish_skill(
    request: Request, principal: ConsumingPrincipalDep, skill_id: uuid.UUID
) -> dict[str, str]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        skill = await session.get(Skill, skill_id)
        if skill is None or skill.owner_user_id != principal.user_id:
            raise errors.not_found()
        publication = await skills.submit_for_review(session, skill)
        return {"publication_id": str(publication.id), "status": publication.status.value}


@router.get("/skills/community", summary="The published community library")
async def community_skills(
    request: Request,
    principal: PrincipalDep,
    before: datetime | None = None,
    limit: int = Query(default=25, ge=1),
) -> list[SkillResponse]:
    """Cursor-paginated. `limit` is capped at 100 rather than refused above it, and must be
    positive: Postgres rejects a negative `LIMIT`, so an unvalidated one was a `500`."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await skills.community_library(session, limit=min(limit, 100), before=before)
        return [_skill_response(entry, user_id=principal.user_id) for entry in found]


@router.get("/skills/{skill_id}", summary="Read one skill, body included")
async def get_skill(
    request: Request, principal: PrincipalDep, skill_id: uuid.UUID
) -> SkillDetailResponse:
    """One skill's full body, for a skill the caller may invoke (§15.3).

    A student could list their skills and invoke them but not read one back, so editing a
    skill meant reconstructing its body from memory. This returns it — the caller's own, or
    a platform skill, refused identically to a missing one for anything else (§21.2)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        skill = await session.get(Skill, skill_id)
        if skill is None or (
            skill.owner_user_id is not None and skill.owner_user_id != principal.user_id
        ):
            raise errors.not_found()
        return SkillDetailResponse(
            id=skill.id,
            provenance=SkillProvenance(skill.provenance.value),
            name=skill.name,
            description=skill.description,
            status=SkillStatus(skill.status.value),
            body=skill.body,
            owned_by_me=skill.owner_user_id == principal.user_id,
        )


@router.post("/skills/{skill_id}/adopt", summary="Adopt a published skill")
async def adopt_skill(
    request: Request, principal: ConsumingPrincipalDep, skill_id: uuid.UUID
) -> SkillResponse:
    """§15.4: only a publicly *listed* skill may be adopted — a private,
    unpublished skill's body is another student's own content, and `session.get`
    alone would let any authenticated caller read it by guessing an id."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        published = await session.get(Skill, skill_id)
        if published is None:
            raise errors.not_found()
        listed = await session.execute(
            select(SkillPublication).where(
                SkillPublication.skill_id == skill_id,
                SkillPublication.status == SkillPublicationStatus.LISTED,
            )
        )
        if listed.scalars().first() is None:
            raise errors.not_found()
        copy = await skills.adopt(
            session,
            published,
            adopting_user_id=principal.user_id,
            subscription=principal.entitlements.subscription,
        )
        return _skill_response(copy, user_id=principal.user_id)


def _skill_response(skill: Skill, *, user_id: uuid.UUID) -> SkillResponse:
    return SkillResponse(
        id=skill.id,
        provenance=SkillProvenance(skill.provenance.value),
        name=skill.name,
        description=skill.description,
        status=SkillStatus(skill.status.value),
        owned_by_me=skill.owner_user_id == user_id,
    )


# ---------------------------------------------------------- internal: skill review ---


def _skill_review_secret(request: Request) -> str | None:
    return accounts_runtime_of(request).settings.skill_review_api_secret


require_skill_review_request = operator_signature(_skill_review_secret, surface="skill_review")
"""Refuse anything that is not a valid signed request to the skill-review surface (§15.4).

The operator scheme every machine surface uses (`security.signed_requests.operator_signature`),
against this surface's **own secret**: listing a community skill and minting paid subscription
seats are two authorities, and one credential should not carry both."""

SkillReviewRequest = Depends(require_skill_review_request)
"""The dependency the community-skill review routes declare (§15.4)."""


@internal_router.get(
    "/skill-publications", dependencies=[SkillReviewRequest], summary="Pending publications"
)
async def pending_publications(request: Request) -> list[dict[str, str]]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await session.execute(
            select(SkillPublication).where(
                SkillPublication.status == SkillPublicationStatus.PENDING
            )
        )
        return [{"id": str(row.id), "skill_id": str(row.skill_id)} for row in found.scalars().all()]


@internal_router.get(
    "/skill-publications/{publication_id}",
    dependencies=[SkillReviewRequest],
    summary="Read one pending publication in full (§15.4)",
)
async def read_publication(request: Request, publication_id: uuid.UUID) -> dict[str, str]:
    """The skill under review, body included.

    The reviewer decides on the skill's *content*, so the review surface has to return it:
    a listing endpoint that named only ids made a real review a direct database read, which
    is exactly the step an audited surface exists to avoid. Signed-request-gated, and it
    returns one publication's own skill rather than anything a student-facing route
    reveals.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        publication = await session.get(SkillPublication, publication_id)
        if publication is None:
            raise errors.not_found()
        skill = await session.get(Skill, publication.skill_id)
        if skill is None:
            raise errors.not_found()
        return {
            "publication_id": str(publication.id),
            "status": publication.status.value,
            "skill_id": str(skill.id),
            "name": skill.name,
            "description": skill.description,
            "body": skill.body,
        }


@internal_router.post(
    "/skill-publications/{publication_id}/decide",
    dependencies=[SkillReviewRequest],
    summary="Decide a publication (§15.4)",
)
async def decide_publication(
    request: Request, publication_id: uuid.UUID, body: PublicationDecisionRequest
) -> dict[str, str]:
    """A signed request authenticates the *caller's tooling*, not an individual staff
    account (`eulen/billing/admin.py`'s own pattern) — there is no `users` row behind
    it to attribute the decision to, so `reviewer_id` stays null. `note` is where the
    operator records who actually made the call, in free text, exactly as the
    provisioning surface leaves an audit trail in its own log line rather than in a
    foreign key nothing here can populate."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        publication = await session.get(SkillPublication, publication_id)
        if publication is None:
            raise errors.not_found()
        decided = await skills.decide_publication(
            session,
            publication,
            reviewer_id=None,
            listed=body.listed,
            note=body.note,
        )
        return {"status": decided.status.value}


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


def _member_response(member: StudyGroupMember, display_name: str | None) -> MemberResponse:
    return MemberResponse(
        group_id=member.group_id,
        user_id=member.user_id,
        role=member.role,
        display_name=display_name,
    )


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
        resolution=report.resolution,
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
    """The owner's settings (§7.9): whether participants may stop or steer each other's
    running turns. Off by default, and it binds the owner too."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            await study_groups.set_steering(
                session,
                group,
                requesting_user_id=principal.user_id,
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
        try:
            affected = await study_groups.delete_group(
                session, group, requesting_user_id=principal.user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
    await _publish_turns(runtime, affected)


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


@router.post("/study-groups/join", summary="Redeem an invite")
async def join_group(
    request: Request, principal: ConsumingPrincipalDep, body: RedeemInviteRequest
) -> MemberResponse:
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
        return _member_response(member, principal.user.display_name)


@router.get("/study-groups/{group_id}/members", summary="List a group's members")
async def list_members(
    request: Request, principal: PrincipalDep, group_id: uuid.UUID
) -> list[MemberResponse]:
    """Who is in the group, at which role, under which name — §16.5's "visible
    permissions", and what a shared thread's authors are rendered by."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        found = await study_groups.members_of(session, group.id)
        return [_member_response(member, name) for member, name in found]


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
        try:
            affected = await study_groups.remove_member(
                session, group, requesting_user_id=principal.user_id, target_user_id=user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        except study_groups.GroupConflictError as error:
            raise errors.invalid_scope(str(error)) from error
    await _publish_turns(runtime, affected)


@router.get("/study-groups/{group_id}/threads", summary="A group's shared threads")
async def list_group_threads(
    request: Request,
    principal: PrincipalDep,
    group_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = THREAD_PAGE_SIZE,
    cursor: datetime | None = None,
) -> ThreadPage:
    """The threads shared through this group, newest first, cursor-paginated (§26.3)."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        _participating(principal)
        threads = await chat_service.shared_threads(session, group.id, limit=limit, before=cursor)
        return ThreadPage(
            threads=tuple(ThreadResponse.of(thread) for thread in threads),
            next_cursor=threads[-1].created_at if len(threads) == limit else None,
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
            )
        except study_groups.GroupConflictError as error:
            raise errors.invalid_scope(str(error)) from error
        return _report_response(filed)


@router.get("/study-groups/{group_id}/reports", summary="A group's reports (owner)")
async def list_reports(
    request: Request, principal: PrincipalDep, group_id: uuid.UUID
) -> list[ReportResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await _group_of(session, group_id, principal)
        try:
            listings = await study_groups.reports_of(
                session, group, requesting_user_id=principal.user_id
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
                session, group, report_id, requesting_user_id=principal.user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_group_owner() from error
        return _report_response(listing)


__all__ = ["internal_router", "router"]
