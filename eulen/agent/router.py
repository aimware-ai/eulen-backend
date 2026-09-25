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
from datetime import UTC, datetime

from fastapi import APIRouter, Query, Request, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.dependencies import ConsumingPrincipalDep, PrincipalDep
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.subscriptions import Subscription
from eulen.agent import council, deep_research, skills, study_groups, tasks
from eulen.agent.jobs import RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    CouncilTake,
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
    ScheduledTask,
    Skill,
    SkillProvenance,
    SkillPublication,
    SkillPublicationStatus,
    StudyGroup,
    TaskRun,
)
from eulen.agent.runtime import AgentRuntime, runtime_of
from eulen.agent.schemas import (
    CouncilRequest,
    CouncilResponse,
    CouncilTakeResponse,
    DeepResearchRequest,
    DeepResearchResponse,
    InviteRequest,
    InviteResponse,
    MemberResponse,
    PublicationDecisionRequest,
    RedeemInviteRequest,
    SkillPatch,
    SkillRequest,
    SkillResponse,
    StudyGroupRequest,
    StudyGroupResponse,
    TaskRequest,
    TaskResponse,
    TaskRunResponse,
)
from eulen.billing.admin import SignedRequest
from eulen.chat import service as chat_service
from eulen.data.engine import Database
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.worker import queue_for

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
) -> DeepResearchResponse:
    """§32.21: every tenant filter is application code, and this is the one for a
    thread — `chat_service.thread_for` is the same ownership-checked lookup
    `chat/router.py` uses for every thread-scoped route, reused here so a Deep
    Research run cannot be pointed at a thread that is not the caller's own."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        thread = await chat_service.thread_for(session, thread_id, principal.user_id)
        if thread is None:
            raise errors.not_found()
        run = await deep_research.start(
            session,
            user=principal.user,
            subscription=principal.entitlements.subscription,
            thread_id=thread.id,
            query=body.query,
            confirmed=body.confirmed,
            credit_service=runtime.credits,
            settings=runtime.settings,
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
        return DeepResearchResponse(
            id=run.id,
            thread_id=run.thread_id,
            status=run.status,
            query=run.query,
            batches_completed=run.batches_completed,
            confidence=run.confidence,
            stop_reason=run.stop_reason,
            message_id=run.message_id,
            started_at=run.started_at,
            finished_at=run.finished_at,
        )


@router.post("/deep-research/{run_id}/cancel", summary="Cancel a Deep Research run")
async def cancel_deep_research(
    request: Request, principal: ConsumingPrincipalDep, run_id: uuid.UUID
) -> DeepResearchResponse:
    """First-class cancellation (§12.3): the running job checks status between
    batches and settles against work actually performed, never a hard stop that
    leaves the reservation unaccounted for.

    **A run cancelled before its job started is released here, because nothing else
    ever will be.** `deep_research.execute` returns at once for a run that is no longer
    `queued` or `running` — which is what makes a redelivered job a no-op (§24.3) — so a
    run cancelled while still queued never reaches the settlement in its `finally`. The
    whole reservation goes back (§18.5: a cancelled operation never leaves a student
    charged), with nothing performed. The row is locked for the decision, and the job
    takes the same lock to move `queued` to `running`, so exactly one side releases."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None or run.user_id != principal.user_id:
            raise errors.not_found()
        if run.status is DeepResearchStatus.QUEUED:
            await _close_unstarted(
                runtime,
                session,
                run,
                principal.entitlements.subscription,
                status=DeepResearchStatus.CANCELLED,
                stop_reason=DeepResearchStopReason.CANCELLED,
            )
        elif run.status is DeepResearchStatus.RUNNING:
            run.status = DeepResearchStatus.CANCELLED
        await session.flush()
    return await _deep_research_response(runtime.database, run_id, principal.user_id)


async def _dispatch(runtime: AgentRuntime, job: str, target_id: uuid.UUID) -> bool:
    """Hand one reserved run to the long-running queue, and say whether it arrived.

    Unlike an attachment, a queued Deep Research run or Council session is **holding a
    reservation**, and nothing sweeps a queued row back into the queue. A run no worker
    will ever pick up is therefore a student charged for work that never happens, so a
    failed dispatch is not logged and left pending the way an upload is — the caller
    closes the run and releases the reservation.
    """
    if runtime.queue is None:
        logger.warning("No job queue is reachable; the run cannot be dispatched")
        return False
    try:
        await runtime.queue.enqueue_job(job, str(target_id), _queue_name=queue_for(job).value)
    except BROKER_UNAVAILABLE:
        logger.warning(
            "A reserved run could not be enqueued",
            exc_info=True,
            extra={"agent_job": job, "agent_run_id": str(target_id)},
        )
        return False
    return True


async def _release_unstarted(
    runtime: AgentRuntime,
    session: AsyncSession,
    reservation_id: uuid.UUID | None,
    subscription: Subscription,
) -> None:
    """Return the whole of a reservation whose work never started (§18.5)."""
    if reservation_id is None:
        return
    await runtime.credits.close(
        session,
        subscription,
        reservation_id=reservation_id,
        performed=False,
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
    request: Request, principal: ConsumingPrincipalDep, body: CouncilRequest
) -> CouncilResponse:
    if not entitlements_for(principal.entitlements.subscription).council:
        raise errors.not_entitled()
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        session_row = await council.start(
            session,
            user=principal.user,
            subscription=principal.entitlements.subscription,
            question=body.question,
            credit_service=runtime.credits,
        )
        session_id = session_row.id
    if not await _dispatch(runtime, RUN_COUNCIL, session_id):
        await _abandon_council(runtime, session_id, principal.entitlements.subscription)
        raise errors.provider_unavailable()
    return await _council_response(runtime.database, session_id, principal.user_id)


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
    runtime = runtime_of(request)
    return await _council_response(runtime.database, session_id, principal.user_id)


async def _council_response(
    database: Database, session_id: uuid.UUID, user_id: uuid.UUID
) -> CouncilResponse:
    async with database.session() as session:
        found = await session.get(CouncilSession, session_id)
        if found is None or found.user_id != user_id:
            raise errors.not_found()
        takes = await session.execute(
            select(CouncilTake)
            .where(CouncilTake.session_id == session_id)
            .order_by(CouncilTake.created_at)
        )
        return CouncilResponse(
            id=found.id,
            question=found.question,
            status=found.status,
            takes=[
                CouncilTakeResponse(
                    stage=take.stage.value,
                    agent_role=take.agent_role,
                    content=take.content,
                )
                for take in takes.scalars().all()
            ],
            finished_at=found.finished_at,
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
                monitoring_target_url=body.monitoring_target_url,
                skill_id=body.skill_id,
            )
        except tasks.TaskValidationError as error:
            raise errors.invalid_scope(str(error)) from error
        return _task_response(task)


@router.get("/tasks", summary="List standing agent tasks")
async def list_tasks(request: Request, principal: PrincipalDep) -> list[TaskResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await session.execute(
            select(ScheduledTask)
            .where(ScheduledTask.user_id == principal.user_id)
            .order_by(ScheduledTask.created_at.desc())
        )
        return [_task_response(task) for task in found.scalars().all()]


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
            await tasks.resume(session, task, now=datetime.now(UTC))
        else:
            await tasks.cancel(session, task)
        return _task_response(task)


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
            )
            for run in found.scalars().all()
        ]


def _task_response(task: ScheduledTask) -> TaskResponse:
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
        consecutive_failures=task.consecutive_failures,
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
            max_entries=runtime.settings.skill_catalog_max_entries,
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
        owned_by_me=skill.owner_user_id == user_id,
    )


# ---------------------------------------------------------- internal: skill review ---


@internal_router.get(
    "/skill-publications", dependencies=[SignedRequest], summary="Pending publications"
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


@internal_router.post(
    "/skill-publications/{publication_id}/decide",
    dependencies=[SignedRequest],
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
        )
        return StudyGroupResponse(id=group.id, name=group.name, owner_user_id=group.owner_user_id)


@router.post("/study-groups/{group_id}/invites", summary="Create an invite")
async def create_invite(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, body: InviteRequest
) -> InviteResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await session.get(StudyGroup, group_id)
        if group is None:
            raise errors.not_found()
        try:
            token, expires_at = await study_groups.create_invite(
                session,
                group,
                requesting_user_id=principal.user_id,
                role=body.role,
                ttl_hours=runtime.settings.study_group_invite_ttl_hours,
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_entitled() from error
        except study_groups.InviteInvalidError as error:
            # An invite for the `owner` role: ownership has no succession (§16.5), so the
            # request is well-typed and cannot be honoured — a validation refusal, not a 500.
            raise errors.invalid_scope(str(error)) from error
        return InviteResponse(token=token, expires_at=expires_at)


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
        return MemberResponse(user_id=member.user_id, role=member.role)


@router.get("/study-groups/{group_id}/members", summary="List a group's members")
async def list_members(
    request: Request, principal: PrincipalDep, group_id: uuid.UUID
) -> list[MemberResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        found = await study_groups.members_of(session, group_id)
        if not any(member.user_id == principal.user_id for member in found):
            raise errors.not_found()
        return [MemberResponse(user_id=member.user_id, role=member.role) for member in found]


@router.delete(
    "/study-groups/{group_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a member",
)
async def remove_member(
    request: Request, principal: ConsumingPrincipalDep, group_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        group = await session.get(StudyGroup, group_id)
        if group is None:
            raise errors.not_found()
        try:
            await study_groups.remove_member(
                session, group, requesting_user_id=principal.user_id, target_user_id=user_id
            )
        except study_groups.NotGroupOwnerError as error:
            raise errors.not_entitled() from error


__all__ = ["internal_router", "router"]
