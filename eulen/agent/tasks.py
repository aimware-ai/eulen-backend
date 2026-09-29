"""Agent tasks & the scheduler: all three shapes over one durable schedule (§14).

**One shared UX contract binds all three** (§14.1): the student always knows a task is
running, always gets a real result or an honest "nothing worth surfacing yet", and can
cancel or edit a standing task at any time.

**Layered on `eulen/data/scheduling.py`'s generic due-work mechanism, not a second
scheduler** (§14.2, §32.8). That module's own due-work rows are ephemeral — the
dispatcher deletes a row the instant it is successfully enqueued, well before the ARQ
job it names actually runs, and the job receives only that row's own (now-meaningless)
id. So `task_runs` and `due_work` are made to **share one id**: this module constructs
the `DueWork` row directly (rather than through `DueWorkRepository.schedule`, which
always mints its own id) with `DueWork.id` set to the `TaskRun.id` it is scheduling —
`task_runs` is Phase 10's own durable table and survives the dispatch, so the job can
look up everything it needs by the one id ARQ actually hands it.

**Dormancy is never stored, and downgrade needs no special handling** (§14.5, §32.58).
A schedule keeps ticking regardless of the owner's tier; each tick re-checks
`entitlements_for(subscription).agent_tasks` live and records a `skipped` run if it is
false, then reschedules the *next* tick exactly as it would have anyway. A student who
re-upgrades resumes at their exact `next_run_at` because nothing about the schedule
ever depended on their tier in the first place.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors
from eulen.accounts.credits import Admission, CreditService, VendorUse, refusal_error
from eulen.accounts.entitlements import entitlements_for, permits
from eulen.accounts.ledger import Purpose, Reservation, Settlement
from eulen.accounts.metering import Action
from eulen.accounts.models import Language, ReasoningTemperature, User
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import deep_research, monitoring, scheduling, skills
from eulen.agent.models import (
    ScheduledTask,
    ScheduleKind,
    TaskKind,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.analytics.vendors import Vendor
from eulen.chat import service as chat_service
from eulen.chat.models import MessageRole, Thread
from eulen.chat.streaming import NotificationStream
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.inference.admission import AdmissionController
from eulen.inference.client import InferenceClient, InferenceError, InferenceRequest
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.metered import ceiling_bound, request_bound
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import effort_for
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import count_messages
from eulen.inference.wire import Message as WireMessage
from eulen.inference.wire import serialise
from eulen.knowledge import passages, retrieval
from eulen.knowledge.external.firecrawl import NAME as FIRECRAWL
from eulen.knowledge.external.firecrawl import FirecrawlClient
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.sources import SourceRequest
from eulen.retention import recap
from eulen.retention.models import NotificationCategory
from eulen.retention.notifications import Notifier

logger = logging.getLogger(__name__)

RUN_SCHEDULED_TASK: Final = "run_scheduled_task"
"""The job's name — the ARQ registry entry, and `due_work.kind` (§14.2)."""

MONITORING_DIGEST_TEMPLATE: Final = (
    "The page {url} changed. Here is an excerpt of what it now says:\n\n{excerpt}\n\n"
    "Summarise, in a sentence or two, what appears to be new or different — the "
    "student is watching this page for exactly this kind of update."
)

DEADLINE_PREP_INSTRUCTION_TEMPLATE: Final = (
    "The student is preparing for: {instruction}. Build the next increment of study "
    "material toward it — practice questions, a plan, or a summary of what to cover "
    "next — using whatever course material is available. Be concrete and actionable."
)

TASK_TEMPERATURE: Final = ReasoningTemperature.LOW
"""The rung a background task's own phrasing call runs at (§9.5, §14).

`Purpose.AGENT_TASK` is **not** one of `UNREASONED_PURPOSES`, so `effort_for` requires a
dial position and raises without one. These two calls have no student dial to read: they
run on a schedule, with no turn and no composer behind them, so the rung is fixed here in
the same way and for the same reason `retention/recap.py` fixes `RECAP_TEMPERATURE` for
the third call that shares this purpose.

**Low rather than higher**, because both shapes are phrasing over material that has
already been gathered — a digest of one page excerpt, and an assembly pass over passages
retrieval has already ranked — rather than reasoning a student is waiting on. It is the
cheapest rung a student can select, so a task can never cost more per call than the turn
that scheduled it would have.
"""


class TaskValidationError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)


async def create(
    session: AsyncSession,
    *,
    user: User,
    subscription: Subscription,
    thread_id: uuid.UUID,
    kind: TaskKind,
    instruction: str,
    schedule_kind: ScheduleKind,
    timezone_name: str,
    rrule: str | None,
    deadline_at: datetime | None,
    monitoring_target_url: str | None,
    skill_id: uuid.UUID | None,
    now: datetime | None = None,
) -> ScheduledTask:
    """Create one standing task and schedule its first occurrence (§14.1, §14.2).

    Escape-only (§14.1), enforced the same way every other tier gate is: a live
    `entitlements_for` check, refused with the typed, honest `not_entitled` response
    rather than a generic one.
    """
    if not permits(entitlements_for(subscription), Action.AGENT_TASK):
        raise errors.not_entitled()

    moment = now if now is not None else datetime.now(UTC)
    if kind is TaskKind.RECURRING_MONITORING and not monitoring_target_url:
        raise TaskValidationError("A recurring monitoring task needs a target URL.")
    if schedule_kind is ScheduleKind.DEADLINE and deadline_at is None:
        raise TaskValidationError("A deadline-scheduled task needs a deadline.")
    if schedule_kind is ScheduleKind.RECURRING and not rrule:
        raise TaskValidationError("A recurring task needs a recurrence rule.")

    try:
        scheduling.resolve_zone(timezone_name)
        if rrule:
            scheduling.validate_recurrence(rrule, timezone_name=timezone_name, now=moment)
            next_run = scheduling.next_occurrence(
                rrule,
                timezone_name=timezone_name,
                after=moment,
                anchor=moment,
                deadline=deadline_at,
            )
        else:
            next_run = deadline_at
    except (
        scheduling.InvalidTimezoneError,
        scheduling.InvalidRecurrenceError,
        scheduling.IntervalTooShortError,
    ) as error:
        # §14.2's refusals are the student's schedule failing a stated rule, not a fault:
        # an unknown zone, a rule that does not parse, one denser than the five-minute
        # floor. Raised as the validation error the route answers with a typed `422`;
        # left as themselves they escaped the route as a `500`.
        raise TaskValidationError(str(error)) from error

    # A deadline already behind us is no future occurrence either: scheduled as given, it
    # would be claimed the moment the dispatcher next polled, preparing for a date that
    # has passed.
    if next_run is None or next_run <= moment:
        raise TaskValidationError("This schedule has no future occurrence.")

    task = ScheduledTask(
        user_id=user.id,
        thread_id=thread_id,
        kind=kind,
        instruction=instruction,
        skill_id=skill_id,
        schedule_kind=schedule_kind,
        rrule=rrule,
        timezone=timezone_name,
        next_run_at=next_run,
        deadline_at=deadline_at,
        status=TaskStatus.ACTIVE,
        monitoring_target_url=monitoring_target_url,
        # The recurrence's fixed anchor (`scheduling._anchor`), so it is set to the instant
        # the first occurrence was computed from rather than left to the database's clock:
        # every later lookup must walk the same series this one did.
        created_at=moment,
    )
    session.add(task)
    await session.flush()
    await _schedule_run(session, task, at=next_run)
    return task


async def _schedule_run(session: AsyncSession, task: ScheduledTask, *, at: datetime) -> TaskRun:
    """Open one `task_runs` row and the `due_work` row it shares an id with (§14.2).

    Constructs `DueWork` directly rather than through `DueWorkRepository.schedule`,
    which always mints its own id — see this module's docstring for why the id has to
    be shared. `reference` still carries `(task_id, scheduled_instant)` for the
    dispatcher's own idempotent-enqueue guarantee, layered on top of `task_runs`' own
    unique constraint on the same pair.
    """
    run = TaskRun(task_id=task.id, scheduled_instant=at, status=TaskRunStatus.RUNNING)
    session.add(run)
    await session.flush()
    session.add(
        DueWork(
            id=run.id,
            kind=RUN_SCHEDULED_TASK,
            reference=f"{task.id}:{at.isoformat()}",
            owner_user_id=task.user_id,
            next_run_at=at,
        )
    )
    await session.flush()
    return run


async def pause(session: AsyncSession, task: ScheduledTask) -> None:
    """A student's own pause (§14.1): withdraw the pending schedule and stop.

    Distinct from downgrade dormancy (§32.58, §14.5), which leaves everything
    untouched — this is the student asking, so the pending `due_work` row genuinely
    should not fire, and there is no "resume where it was" question to answer since
    nothing about the task's own next-run computation has been lost.
    """
    task.status = TaskStatus.PAUSED
    await session.flush()
    await _drop_pending(session, task.id)


async def cancel(session: AsyncSession, task: ScheduledTask) -> None:
    task.status = TaskStatus.CANCELLED
    await session.flush()
    await _drop_pending(session, task.id)


async def resume(session: AsyncSession, task: ScheduledTask, *, now: datetime) -> None:
    """Resume a paused task from now, computing a fresh next occurrence (§14.1)."""
    if task.status is not TaskStatus.PAUSED:
        return
    next_run = _next_for(task, after=now)
    if next_run is None:
        task.status = TaskStatus.COMPLETED
        await session.flush()
        return
    task.status = TaskStatus.ACTIVE
    task.next_run_at = next_run
    await session.flush()
    await _schedule_run(session, task, at=next_run)


async def _drop_pending(session: AsyncSession, task_id: uuid.UUID) -> None:
    """Withdraw every occurrence that has not started: its `due_work` row **and** its run.

    Both, because the run is not history yet — nothing happened — and because leaving it
    is what broke resuming: `task_runs` is unique on `(task_id, scheduled_instant)`, so a
    task paused before an occurrence and resumed before that same occurrence re-opened a
    run that already existed and failed on the constraint. An occurrence already under way
    (`started_at` set) is left alone; it finishes, and `_advance` sees the task is no longer
    active and schedules nothing after it.
    """
    found = await session.execute(
        select(TaskRun)
        .where(
            TaskRun.task_id == task_id,
            TaskRun.status == TaskRunStatus.RUNNING,
            TaskRun.started_at.is_(None),
        )
        .with_for_update()
    )
    for run in found.scalars().all():
        work = await session.get(DueWork, run.id)
        if work is not None:
            await session.delete(work)
        await session.delete(run)
    await session.flush()


def _next_for(task: ScheduledTask, *, after: datetime) -> datetime | None:
    """The occurrence after `after`, by the same rule `create` scheduled the first one by.

    A rule where the task has one — bounded by its deadline where it has that too — and the
    one-shot deadline otherwise, whatever the schedule kind: `create` decides on the rule's
    presence, and deciding here on the kind instead gave a deadline task with a rule its
    first occurrence from the rule and every later one from the deadline.
    """
    if task.rrule:
        return scheduling.next_occurrence(
            task.rrule,
            timezone_name=task.timezone,
            after=after,
            anchor=task.created_at,
            deadline=task.deadline_at,
        )
    window = scheduling.DeadlineWindow(task.deadline_at) if task.deadline_at else None
    return window.next_run(after=after) if window is not None else None


@dataclass(frozen=True, slots=True)
class TaskCollaborators:
    """The worker-process collaborators one scheduled-task run needs."""

    database: Database
    client: InferenceClient
    structured: StructuredOutput
    admission: AdmissionController
    knowledge: KnowledgeRuntime
    firecrawl: FirecrawlClient
    notifications: NotificationStream
    notifier: Notifier
    """§17.4's two-channel deliverer (Phase 12).

    A task result is one of §17.4's six categories, and §14.3's degraded state is the same
    category carrying a different fact — deliberately not a seventh, because a student's
    preference is about hearing from their tasks at all, and splitting it would let
    somebody silence the failures while keeping the successes."""

    settings: AppSettings
    credits: CreditService


CONTEXT_TASKS: Final = "agent_tasks"
"""Key under which the worker parks this module's collaborators (§24.2's convention,
`eulen/chat/jobs.py`'s pattern followed exactly)."""


async def run_scheduled_task(ctx: dict[str, object], due_work_id: str) -> str:
    """The worker job body: re-check entitlement, execute this kind, reschedule
    (§14.2, §14.5).

    `due_work_id` is what `eulen/scheduler.py::Dispatcher._dispatch` actually enqueues
    — `str(work.id)` — and it equals this run's own `TaskRun.id` by construction
    (`_schedule_run` above), which is what lets this job recover everything it needs
    from a row that is Phase 10's own and was never at risk of being deleted the
    instant the dispatcher enqueued it.
    """
    collaborators = ctx[CONTEXT_TASKS]
    assert isinstance(collaborators, TaskCollaborators)
    run_id = uuid.UUID(due_work_id)

    async with collaborators.database.session() as session:
        # Locked, as `_drop_pending` locks what it withdraws: a pause and this start cannot
        # both win the same occurrence.
        run = await session.get(TaskRun, run_id, with_for_update=True)
        if run is None or run.status is not TaskRunStatus.RUNNING:
            return "already_handled"
        # Recorded as the first thing the job does, so the run history can tell an
        # occurrence that ran from one that was only ever scheduled — and so a pause can
        # tell which occurrences it may still withdraw (`_drop_pending`).
        run.started_at = datetime.now(UTC)
        occurred = run.scheduled_instant
        task = await session.get(ScheduledTask, run.task_id)
        if task is None:
            return "missing_task"
        user = await session.get(User, task.user_id)
        if user is None:
            return "missing_user"
        if user.deleted_at is not None:
            # A deleted account is hidden from Eulen's future responses (§4.6), and a run
            # nobody can read would still spend the account's own windows. The task ends
            # with it, as it would had the student cancelled it, and nothing follows.
            task.status = TaskStatus.CANCELLED
            run.status = TaskRunStatus.SKIPPED
            run.finished_at = datetime.now(UTC)
            run.failure_reason = "This account was deleted."
            return "skipped_deleted"
        subscription = await resolve_subscription(session, task.user_id)
        entitled = permits(entitlements_for(subscription), Action.AGENT_TASK)
        task_id = task.id
        kind = task.kind
        instruction = task.instruction
        thread_id = task.thread_id
        monitoring_url = task.monitoring_target_url
        known_fingerprint = task.monitoring_fingerprint
        language = user.preferred_language
        skill_body = (
            await _skill_body(session, task, task.skill_id, subscription)
            if task.skill_id is not None
            else None
        )

    if not entitled:
        await _finish_run(
            collaborators.database,
            run_id,
            status=TaskRunStatus.SKIPPED,
            failure_reason="This account's tier does not currently include agent tasks.",
        )
        await _advance(
            collaborators.database,
            task_id,
            occurred=occurred,
            max_monitoring_failures=collaborators.settings.monitoring_max_consecutive_failures,
        )
        return "skipped_dormant"

    try:
        if kind is TaskKind.RECURRING_MONITORING:
            outcome = await _run_monitoring(
                collaborators,
                task_id=task_id,
                url=monitoring_url or "",
                known_fingerprint=known_fingerprint,
                thread_id=thread_id,
                author=user.id,
                language=language,
                subscription=subscription,
                skill_body=skill_body,
            )
        elif kind is TaskKind.DEADLINE_PREP:
            outcome = await _run_deadline_prep(
                collaborators,
                thread_id=thread_id,
                author=user.id,
                instruction=instruction,
                language=language,
                subscription=subscription,
                skill_body=skill_body,
            )
        else:
            outcome = await _run_parallel_research(
                collaborators,
                thread_id=thread_id,
                instruction=_with_skill(skill_body, instruction),
                user=user,
                subscription=subscription,
            )
    except Exception:
        logger.exception("Scheduled task run failed", extra={"scheduled_task_id": str(task_id)})
        await _finish_run(
            collaborators.database,
            run_id,
            status=TaskRunStatus.FAILED,
            failure_reason="An internal error stopped this run.",
        )
        await _advance(
            collaborators.database,
            task_id,
            occurred=occurred,
            max_monitoring_failures=collaborators.settings.monitoring_max_consecutive_failures,
            failed=True,
        )
        return "failed"

    await _finish_run(
        collaborators.database,
        run_id,
        status=TaskRunStatus.SUCCEEDED,
        result_ref=outcome.result_ref,
        surfaced=outcome.surfaced,
        credits_settled=outcome.credits_settled,
        failure_reason=outcome.failure_reason,
    )
    await _advance(
        collaborators.database,
        task_id,
        occurred=occurred,
        max_monitoring_failures=collaborators.settings.monitoring_max_consecutive_failures,
        failed=outcome.failure_reason is not None,
    )
    if outcome.surfaced or outcome.failure_reason is not None:
        # §14.3's honest failure state reaches the student as a notification of its own
        # rather than as silence: "a task that cannot locate its target records the reason
        # and surfaces a degraded state — never 'nothing new'". A run that genuinely found
        # nothing surfaces nothing, which is §14.1's default and a different fact.
        await collaborators.notifier.raise_for(
            user.id,
            category=NotificationCategory.AGENT_TASK_RESULT,
            payload={
                "task_id": str(task_id),
                "task": recap.label(instruction),
                "result_ref": outcome.result_ref,
                "degraded": outcome.failure_reason is not None,
            },
            at=datetime.now(UTC),
        )
    return "ok"


async def _skill_body(
    session: AsyncSession, task: ScheduledTask, skill_id: uuid.UUID, subscription: Subscription
) -> str | None:
    """The body of the skill this task was created with, if it may still be invoked.

    Resolved through `skills.resolve_invocation`, the same gate a chat turn's invocation
    passes (§15.2): active, the owner's own or a platform skill, and not dormant on the
    owner's current tier (§15.5). A skill the student has since switched off is not
    applied, and the task runs on its own instruction exactly as one created without a
    skill does — the student's switching it off is the instruction to stop using it.
    """
    try:
        return await skills.resolve_invocation(
            session, user_id=task.user_id, skill_id=skill_id, subscription=subscription
        )
    except skills.SkillNotInvocableError:
        logger.info(
            "A task's skill is no longer invocable; running on the instruction alone",
            extra={"scheduled_task_id": str(task.id)},
        )
        return None


def _with_skill(skill_body: str | None, text: str) -> str:
    """`text` as the model reads it with the task's skill invoked (§15.2).

    Exactly `eulen/chat/turn.py`'s folding: the skill's body prefaces the student's own
    words as ordinary user-role content — no new message, no region of its own, nothing
    tool selection could see — which is what "architecturally identical to the student
    typing it" means taken literally.
    """
    return f"{skill_body}\n\n{text}" if skill_body else text


@dataclass(frozen=True, slots=True)
class _RunOutcome:
    surfaced: bool
    result_ref: str | None = None
    credits_settled: Decimal | None = None
    failure_reason: str | None = None


async def _run_monitoring(
    collaborators: TaskCollaborators,
    *,
    task_id: uuid.UUID,
    url: str,
    known_fingerprint: str | None,
    thread_id: uuid.UUID | None,
    author: uuid.UUID,
    language: Language,
    subscription: Subscription,
    skill_body: str | None,
) -> _RunOutcome:
    # §32.73: a scheduled check is background work — nobody is watching a turn — so it takes
    # a pacing slot from §14.3's vendor without ever taking the token a turn needs, and it
    # cannot compete with the paper-passages rung that shares the same vendor.
    if not collaborators.firecrawl.is_configured:
        return _RunOutcome(
            surfaced=False,
            failure_reason="No fetch capability is configured for this deployment.",
        )
    # The scrape is the student's own standing instruction at work, so it is charged to them
    # at its catalogued price (§18.9) — held before it is made, like every other action.
    scrape = (
        await _hold(
            collaborators,
            subscription,
            collaborators.credits.vendor_credits(
                Vendor.FIRECRAWL, collaborators.firecrawl.scrape_credit_bound, datetime.now(UTC)
            ),
        )
    ).reservation
    if scrape is None:
        return _RunOutcome(
            surfaced=False,
            failure_reason="This check was skipped: the student's window could not hold it.",
        )
    async with collaborators.knowledge.pacer.reserve(
        FIRECRAWL,
        timeout_seconds=collaborators.settings.fetch_timeout_seconds,
        background=True,
    ) as decision:
        if not decision.allowed:
            # §14.3's degraded state, which is not §14.3's *lost target* state: "we did not
            # look" and "the page is gone" are different facts and §14.3 forbids reporting the
            # first as the second.
            await _close(collaborators, subscription, scrape, turn=None, vendor=())
            return _RunOutcome(
                surfaced=False,
                failure_reason=(
                    "The monitoring vendor is at Eulen's own ceiling, so this check was "
                    "skipped rather than run."
                ),
            )
        try:
            result = await monitoring.check(
                collaborators.firecrawl, url, known_fingerprint=known_fingerprint
            )
        except BaseException:
            await _close(collaborators, subscription, scrape, turn=None, vendor=(), failed=True)
            raise
    await _close(
        collaborators,
        subscription,
        scrape,
        turn=None,
        vendor=(
            (
                VendorUse(
                    vendor=Vendor.FIRECRAWL,
                    units=result.credits,
                    purpose=Purpose.AGENT_TASK,
                    occurred_at=datetime.now(UTC),
                    step_key=uuid.uuid4().hex,
                ),
            )
            if result.credits
            else ()
        ),
    )

    async with collaborators.database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        if task is not None and result.fingerprint is not None:
            task.monitoring_fingerprint = result.fingerprint
            await session.flush()

    if result.outcome is monitoring.CheckOutcome.TARGET_LOST:
        return _RunOutcome(surfaced=False, failure_reason=result.failure_reason)
    if result.outcome is monitoring.CheckOutcome.UNCHANGED:
        return _RunOutcome(surfaced=False)

    digest = await _summarise_change(
        collaborators,
        url=url,
        excerpt=result.excerpt or "",
        language=language,
        subscription=subscription,
        skill_body=skill_body,
    )
    result_ref: str | None = None
    if digest and thread_id is not None:
        async with collaborators.database.session() as session:
            thread = await session.get(Thread, thread_id)
            if thread is not None:
                message = await chat_service.extend(
                    session, thread, role=MessageRole.ASSISTANT, content=digest, author=author
                )
                result_ref = str(message.id)
    return _RunOutcome(surfaced=True, result_ref=result_ref or digest or result.excerpt)


async def _summarise_change(
    collaborators: TaskCollaborators,
    *,
    url: str,
    excerpt: str,
    language: Language,
    subscription: Subscription,
    skill_body: str | None,
) -> str | None:
    """One short model call turning a raw excerpt into §16.4's monitoring digest.

    Charged to the student like any other agent-task work (§18.9): the call is real work
    the student's standing instruction caused, held at its bound and charged exactly.
    """
    request = InferenceRequest(
        messages=(
            region_a(language),
            WireMessage.user(
                _with_skill(skill_body, MONITORING_DIGEST_TEMPLATE.format(url=url, excerpt=excerpt))
            ),
        ),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, TASK_TEMPERATURE),
    )
    reservation = (
        await _hold(
            collaborators,
            subscription,
            request_bound(collaborators.credits, collaborators.client, request, datetime.now(UTC)),
        )
    ).reservation
    if reservation is None:
        return None
    turn = _turn(collaborators, subscription, reservation)
    text: str | None = None
    failed = False
    try:
        completion = await turn.complete(request)
        text = completion.message.content
    except InferenceError:
        failed = True
        logger.warning("Monitoring digest call failed; surfacing the raw excerpt", exc_info=True)
    await _close(collaborators, subscription, reservation, turn=turn, vendor=(), failed=failed)
    return text


async def _run_deadline_prep(
    collaborators: TaskCollaborators,
    *,
    thread_id: uuid.UUID | None,
    author: uuid.UUID,
    instruction: str,
    language: Language,
    subscription: Subscription,
    skill_body: str | None,
) -> _RunOutcome:
    knowledge = collaborators.knowledge
    prompt = _with_skill(
        skill_body, DEADLINE_PREP_INSTRUCTION_TEMPLATE.format(instruction=instruction)
    )
    # Held before retrieval, so what the retrieval rungs spend is charged to this task too
    # (§18.9). The prompt is not assembled yet, so it is bounded by what it can at most
    # contain: the instruction and `top_k` passages at the chunker's largest.
    admission = await _hold(
        collaborators,
        subscription,
        ceiling_bound(
            collaborators.credits,
            collaborators.client,
            input_tokens=input_bound(
                count_messages(
                    serialise(
                        (region_a(language), WireMessage.user(prompt)),
                        attachment_byte_budget=(
                            collaborators.settings.inference_attachment_byte_budget
                        ),
                    )
                )
            )
            + knowledge.top_k * PASSAGE_TOKEN_CEILING,
            effort=effort_for(Purpose.AGENT_TASK, TASK_TEMPERATURE),
            at=datetime.now(UTC),
        ),
    )
    if admission.reservation is None:
        raise refusal_error(admission)
    reservation = admission.reservation
    request = SourceRequest(
        query=_with_skill(skill_body, instruction),
        language=language.value,
        embedding=None,
        wanted=knowledge.top_k,
        deadline_seconds=knowledge.descent_seconds,
        reservation_id=reservation.id,
        background=True,
    )
    grounding = await retrieval.descend(
        knowledge.registry,
        request=request,
        budget=knowledge.budget(),
        eligible=None,
        top_k=knowledge.top_k,
    )
    body = passages.block(grounding.passages, grounding.states()) or ""

    turn = _turn(collaborators, subscription, reservation)
    request_msg = InferenceRequest(
        messages=(region_a(language), WireMessage.user(f"{body}\n\n{prompt}")),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, TASK_TEMPERATURE),
    )
    text = ""
    failed = False
    try:
        completion = await turn.complete(request_msg)
        text = completion.message.content
    except InferenceError:
        failed = True
        logger.warning("Deadline-prep call failed", exc_info=True)

    settlement = await _close(
        collaborators, subscription, reservation, turn=turn, vendor=(), failed=failed
    )

    result_ref: str | None = None
    if text and thread_id is not None:
        async with collaborators.database.session() as session:
            thread = await session.get(Thread, thread_id)
            if thread is not None:
                message = await chat_service.extend(
                    session, thread, role=MessageRole.ASSISTANT, content=text, author=author
                )
                result_ref = str(message.id)

    return _RunOutcome(
        surfaced=bool(text),
        result_ref=result_ref,
        credits_settled=settlement.charged_credits if settlement is not None else None,
    )


PASSAGE_TOKEN_CEILING: Final = 1_600
"""The most tokens one retrieved passage is taken to hold when bounding a prompt that does not
exist yet — the chunker's largest chunk (`ingestion_chunk_characters` 1,400 plus its 150-
character overlap) at one token per character, which no script's tokenisation exceeds."""


async def _hold(
    collaborators: TaskCollaborators, subscription: Subscription, amount: Decimal
) -> Admission:
    """Hold one agent-task action at `amount`; the admission says whether it was."""
    async with collaborators.database.session() as session:
        admission = await collaborators.credits.reserve(
            session,
            subscription,
            action=Action.AGENT_TASK,
            now=datetime.now(UTC),
            hold=hold_credits(usd_of(amount)),
        )
    return admission


def _turn(
    collaborators: TaskCollaborators, subscription: Subscription, reservation: Reservation
) -> MeteredTurn:
    return MeteredTurn(
        client=collaborators.client,
        structured=collaborators.structured,
        admission=collaborators.admission,
        metering=collaborators.credits,
        database=collaborators.database,
        subscription=subscription,
        reservation=reservation,
    )


async def _close(
    collaborators: TaskCollaborators,
    subscription: Subscription,
    reservation: Reservation,
    *,
    turn: MeteredTurn | None,
    vendor: tuple[VendorUse, ...],
    failed: bool = False,
) -> Settlement | None:
    """Charge an agent-task action exactly, or release it where it failed on Eulen's or
    the provider's side or did nothing (§18.5, §20.5)."""
    recorded = turn.recorded if turn is not None else ()
    performed = (turn is not None and turn.performed) or bool(vendor)
    async with collaborators.database.session() as session:
        if performed and not failed:
            return await collaborators.credits.settle(
                session,
                subscription,
                reservation=turn.reservation if turn is not None else reservation,
                calls=recorded,
                vendor=vendor,
                at=datetime.now(UTC),
            )
        await collaborators.credits.release(
            session,
            subscription,
            reservation=turn.reservation if turn is not None else reservation,
            calls=recorded,
            vendor=vendor,
            at=datetime.now(UTC),
        )
    return None


async def _run_parallel_research(
    collaborators: TaskCollaborators,
    *,
    thread_id: uuid.UUID | None,
    instruction: str,
    user: User,
    subscription: Subscription,
) -> _RunOutcome:
    """A parallel-research task's own occurrence launches one real Deep Research run
    (§14.1 item 3), held and charged as `Action.DEEP_RESEARCH` rather than
    `Action.AGENT_TASK` — this is not a second charge for the same shape of work, it is the
    charge for the shape this task actually performs."""
    if thread_id is None:
        return _RunOutcome(surfaced=False, failure_reason="No thread to research into.")
    async with collaborators.database.session() as session:
        run = await deep_research.start(
            session,
            user=user,
            subscription=subscription,
            thread_id=thread_id,
            query=instruction,
            confirmed=True,
            credit_service=collaborators.credits,
            client=collaborators.client,
            settings=collaborators.settings,
        )
        run_id = run.id
    return _RunOutcome(surfaced=True, result_ref=str(run_id))


async def _finish_run(
    database: Database,
    run_id: uuid.UUID,
    *,
    status: TaskRunStatus,
    result_ref: str | None = None,
    surfaced: bool = False,
    credits_settled: Decimal | None = None,
    failure_reason: str | None = None,
) -> None:
    async with database.session() as session:
        run = await session.get(TaskRun, run_id)
        if run is not None:
            run.status = status
            run.finished_at = datetime.now(UTC)
            run.result_ref = result_ref
            run.surfaced = surfaced
            run.credits_settled = credits_settled
            run.failure_reason = failure_reason
            await session.flush()


async def _advance(
    database: Database,
    task_id: uuid.UUID,
    *,
    occurred: datetime,
    max_monitoring_failures: int,
    failed: bool = False,
) -> None:
    """Schedule this task's next occurrence, or complete it (§14.2, §14.3's self-pause).

    The next occurrence follows **both** the one that just ran and the present: the present
    so occurrences missed while nothing ran are skipped rather than fired late in a burst,
    and `occurred` so a run can never book itself again — a job that ran before its own
    instant (a redelivery, a clock a few seconds apart from the dispatcher's) would
    otherwise find that same instant still ahead and re-open it, failing on
    `task_runs`' unique `(task_id, scheduled_instant)`.
    """
    async with database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        if task is None or task.status is not TaskStatus.ACTIVE:
            return
        if failed:
            task.consecutive_failures += 1
        else:
            task.consecutive_failures = 0

        if (
            task.kind is TaskKind.RECURRING_MONITORING
            and task.consecutive_failures >= max_monitoring_failures
        ):
            task.status = TaskStatus.PAUSED
            await session.flush()
            return

        next_run = _next_for(task, after=max(datetime.now(UTC), occurred))
        if next_run is None:
            task.status = TaskStatus.COMPLETED
            await session.flush()
            return
        task.next_run_at = next_run
        task.last_run_at = datetime.now(UTC)
        await session.flush()
        await _schedule_run(session, task, at=next_run)


__all__ = [
    "RUN_SCHEDULED_TASK",
    "TaskCollaborators",
    "TaskValidationError",
    "cancel",
    "create",
    "pause",
    "resume",
    "run_scheduled_task",
]
