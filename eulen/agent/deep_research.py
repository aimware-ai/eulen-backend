"""Deep Research — a durable, resumable, cancellable job over the tool-calling loop
(§12).

## Model Experience

**Model-visible text:** `PLANNING_INSTRUCTION` (one structured call, appended after
region A and the triggering query), `BATCH_INSTRUCTION_TEMPLATE` (appended once per
batch, naming the plan's angles), and `SYNTHESIS_INSTRUCTION` (the final write-up call,
carrying the run's whole deduplicated bibliography exactly as a grounded chat turn's
passage block does).

**Token effect:** the largest single generation this backend produces — up to
`deep_research_batch_ceiling` batches, each up to `deep_research_tool_call_ceiling`
search calls, plus one synthesis pass over the accumulated bibliography. Charged exactly
what every call it made cost at catalogued prices (§18.6), like an ordinary turn.

**KV cache effect:** each batch's own tool-calling loop appends only (§9.4,
`toolloop.py`); across batches, each batch's instruction is itself appended to the
growing, never-rewritten transcript.

---

**The stop condition is computed, never asked for** (§12.3, `stopcondition.py`) — no
model call decides when a run has read enough. **A hard batch ceiling and a hard
tool-call ceiling bound every run regardless of what the confidence signal says**
(§12.3).

**Metered step by step, and the report is paid for first** (§12.3, §18.5, §18.6). `start`
holds the plan, the first research round and the report's synthesis — the synthesis at
its bound, kept aside for the whole run — and every later round is held just before it
runs, from the source the run drew. A round that cannot be held ends the research there
(`CREDIT_CEILING`), and the report is written from what was found: a run the student
started always delivers what it researched, and never costs more than their budget
allowed it to.

**What a run costs depends on how it ended, and whose doing that was.** A run that
completes, or that the student cancels, is charged exactly what its calls cost (§12.3:
"cancellation... settles the ledger against work actually done"). A run that fails on
Eulen's or the provider's side is released and its calls recorded as Eulen's (§20.5).

**Confirmation is a server-enforced precondition, not client courtesy** (§12.2).
`start` refuses outright, before any reservation, when `confirmed` is not `True`.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors
from eulen.accounts.credits import CreditService, Recorded, refusal_error
from eulen.accounts.entitlements import DeepResearchAccess, entitlements_for, permits
from eulen.accounts.ledger import Purpose, Reservation, lock_account, reservation_for
from eulen.accounts.metering import AbsorbedCause, Action
from eulen.accounts.models import Language, ReasoningTemperature, User
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import context as agent_context
from eulen.agent.checkpoint import ResearchCheckpoint
from eulen.agent.models import DeepResearchRun, DeepResearchStatus, DeepResearchStopReason
from eulen.agent.research_tools import EmbedFn, ResearchBudget, SearchContext, build_search_tool
from eulen.agent.stopcondition import RunTermStatistics, StopWeights, new_statistics
from eulen.agent.toolloop import ToolLoopResult, ToolRunSet, run_tool_loop
from eulen.chat import service as chat_service
from eulen.chat.models import MessageCitation, Thread
from eulen.chat.streaming import (
    GenerationStream,
    NotificationStream,
    cancelled,
    done,
    error,
    research_progress,
)
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController
from eulen.inference.client import InferenceClient, InferenceError, InferenceRequest
from eulen.inference.metered import (
    HoldExhaustedError,
    ceiling_bound,
    request_bound,
)
from eulen.inference.metered import (
    Turn as MeteredTurn,
)
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import effort_for
from eulen.inference.structured import StructuredOutput
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import citations as citation_rules
from eulen.knowledge import corpus, passages
from eulen.knowledge.passages import Passage
from eulen.knowledge.runtime import KnowledgeRuntime

logger = logging.getLogger(__name__)

MAX_CITATION_ATTEMPTS: Final = 2
"""Mirrors §10.12's own constant for a chat turn: the report, and one corrective
regeneration, before the terminal uncited degradation."""


class DeepResearchPlan(BaseModel):
    """§12.3's structured plan, stored on `deep_research_runs.plan` (§9.6)."""

    angles: list[str] = Field(default_factory=list)
    """A handful of distinct angles or sub-questions worth researching, in the
    student's own framing."""


PLANNING_INSTRUCTION: Final = (
    "The student wants a deep, multi-source research pass on the question above. "
    "Before searching anything, break it down into a small number of distinct angles "
    "or sub-questions worth investigating separately — the kind of breakdown a "
    "thorough researcher would sketch before starting. Do not answer the question "
    "itself yet."
)

BATCH_INSTRUCTION_TEMPLATE: Final = (
    "Continue researching the student's question using the search tool. "
    "The angles worth covering are: {angles}. "
    "Search for what is still missing rather than repeating earlier searches. "
    "When you have searched enough for this round, stop calling the tool and briefly "
    "note, in a sentence or two, what you found and what still feels thin — you are "
    "not writing the final answer yet."
)

SYNTHESIS_INSTRUCTION: Final = (
    "Write the final research answer to the student's original question, using "
    "everything found across every search above. Be thorough and well-organised, "
    "and honest about where the material is thinner than the question deserves — "
    "present this as well-evidenced rather than as an exhaustive literature review. "
    + passages.CITATION_INSTRUCTION
)
"""§10.8's framing constraint carried into Deep Research too: Elicit's own measured
recall is well below its marketed figure, so the same "well-evidenced, never
exhaustive" posture governs a Deep Research report exactly as it governs any other
grounded answer that drew on academic sources."""


def _stop_weights(settings: AppSettings, *, arabic: bool) -> StopWeights:
    """§12.3's weights and threshold, calibrated separately per language."""
    return StopWeights(
        coverage=settings.deep_research_stop_weight_coverage,
        consistency=settings.deep_research_stop_weight_consistency,
        saturation=settings.deep_research_stop_weight_saturation,
        threshold=(
            settings.deep_research_stop_threshold_ar
            if arabic
            else settings.deep_research_stop_threshold
        ),
    )


async def _mach_runs_in_window(
    session: AsyncSession, user_id: uuid.UUID, *, since: datetime
) -> int:
    """How many Deep Research runs this student has started in the trailing window
    (§12.4), counting the ones that consumed the allowance.

    **A run that failed on Eulen's or the provider's side does not count** (founder,
    2026-10-13). The allowance is for the capability the student actually drew on; a run they
    never received a report from because Eulen could not deliver one — a provider failure, an
    internal error, a dispatch the broker refused — must not burn their single Mach slot, and
    excluding it here *is* the refund, atomically: the run's terminal `failed` state and this
    count are the same row read at different times, so there is no separate credit to return
    and no window in which the two disagree. A run the student **cancelled** counts, because
    that is the student's own choice to have drawn on it (§12.3 settles a cancelled run against
    the work it performed).

    Read under the account lock `start` takes before calling this, so two concurrent starts
    cannot both see room for the one run (§12.4).
    """
    count = await session.scalar(
        select(func.count())
        .select_from(DeepResearchRun)
        .where(
            DeepResearchRun.user_id == user_id,
            DeepResearchRun.created_at >= since,
            DeepResearchRun.status != DeepResearchStatus.FAILED,
        )
    )
    return int(count or 0)


def _planning_request(
    language: Language,
    query: str,
    dial: ReasoningTemperature,
    context: tuple[WireMessage, ...] = (),
) -> InferenceRequest:
    """The plan call, with the thread's conversation ahead of the query where one was given
    (§12.2). No region B and no memory — see `eulen/agent/context`."""
    return InferenceRequest(
        messages=(
            region_a(language),
            *context,
            WireMessage.user(query),
            WireMessage.user(PLANNING_INSTRUCTION),
        ),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=effort_for(Purpose.DEEP_RESEARCH_PLAN, dial),
    )


def synthesis_reserve(
    metering: CreditService,
    client: InferenceClient,
    dial: ReasoningTemperature,
    at: datetime,
) -> Decimal:
    """What a run keeps aside for its report from the first step (§12.3).

    The synthesis at its hard bound: its whole input at the context budget and its full
    output cap. A real synthesis reads the run's transcript and the passages it gathered —
    at most `deep_research_search_result_budget` of them — so the budget is a ceiling it
    never approaches, and the difference is refunded when the run settles.
    """
    return ceiling_bound(
        metering,
        client,
        input_tokens=metering.settings.context_budget_tokens,
        effort=effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, dial),
        at=at,
    )


def opening_hold(
    metering: CreditService,
    client: InferenceClient,
    *,
    language: Language,
    query: str,
    dial: ReasoningTemperature,
    at: datetime,
    context: tuple[WireMessage, ...] = (),
) -> Decimal:
    """What a run holds to start: its plan, its first research round, and its report.

    The first round reads what the plan read plus one instruction, so it is bounded by the
    plan's own prompt. Held at start so an admitted run always researches at least once and
    always reports; every round after it is held as it comes (`Turn.enable_steps`). The
    thread's conversation, where one travels with the request, is part of what the plan reads
    and so part of what the hold must cover.
    """
    plan = request_bound(metering, client, _planning_request(language, query, dial, context), at)
    return hold_credits(usd_of(plan * 2 + synthesis_reserve(metering, client, dial, at)))


async def start(
    session: AsyncSession,
    *,
    user: User,
    subscription: Subscription,
    thread_id: uuid.UUID,
    query: str,
    confirmed: bool,
    credit_service: CreditService,
    client: InferenceClient,
    settings: AppSettings,
    now: datetime | None = None,
) -> DeepResearchRun:
    """§12.2's one entry point for both doors: refuse, hold, then open the run.

    Refuses in this order, each a distinct honest reason (§26.3): unconfirmed, then
    not entitled, then Mach's own rolling allowance, then the general pool's own
    admission. Nothing expensive happens before the last of these — the hold is the
    first thing that can cost anything.
    """
    if not confirmed:
        raise errors.confirmation_required()

    moment = now if now is not None else datetime.now(UTC)
    entitlements = entitlements_for(subscription)
    if not permits(entitlements, Action.DEEP_RESEARCH):
        raise errors.not_entitled()

    if entitlements.deep_research is DeepResearchAccess.LIMITED:
        # Serialise this student's Mach admissions for the rest of the transaction, so the
        # count and the insert it permits are one decision: two concurrent starts would
        # otherwise both read room for the single run and both take it. It is the same lock
        # `credit_service.reserve` takes, taken here only because the allowance is counted
        # *before* that call (§12.4) — re-locking the same row in the same transaction is free.
        await lock_account(session, user.id)
        window_start = moment - timedelta(days=5)
        if (
            await _mach_runs_in_window(session, user.id, since=window_start)
            >= settings.deep_research_mach_run_cap_per_5d
        ):
            raise errors.deep_research_allowance_exhausted()

    # The thread's own recent messages, region C and nothing else — part of what the plan reads
    # and therefore part of the hold (§12.2, `eulen/agent/context`). The route has already
    # proved the caller may post in this thread.
    context = await agent_context.conversation(
        session, thread_id, author_id=user.id, limit=settings.agent_context_max_messages
    )
    admission = await credit_service.reserve(
        session,
        subscription,
        action=Action.DEEP_RESEARCH,
        now=moment,
        hold=opening_hold(
            credit_service,
            client,
            language=user.preferred_language,
            query=query,
            dial=user.reasoning_default,
            at=moment,
            context=context,
        ),
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    run = DeepResearchRun(
        user_id=user.id,
        thread_id=thread_id,
        status=DeepResearchStatus.QUEUED,
        query=query,
        # The dial this hold was computed at, captured here so the worker serves exactly what was
        # held and charged for (founder, 2026-10-13; `deep_research_runs.reasoning_temperature`).
        reasoning_temperature=user.reasoning_default.value,
        reservation_id=admission.reservation.id,
        credits_reserved=admission.reservation.credits,
    )
    session.add(run)
    await session.flush()
    return run


class RunCollaborators:
    """The worker-process collaborators one run needs, held together so `execute`'s
    signature stays readable — the same shape `AttachmentIngestor` and
    `BookLibraryIngestor` already take their own collaborators in."""

    def __init__(
        self,
        *,
        database: Database,
        client: InferenceClient,
        structured: StructuredOutput,
        admission: AdmissionController,
        credit_service: CreditService,
        knowledge: KnowledgeRuntime,
        stream: GenerationStream,
        notifications: NotificationStream,
        settings: AppSettings,
        embed: EmbedFn | None = None,
    ) -> None:
        self.database = database
        self.client = client
        self.structured = structured
        self.admission = admission
        self.credits = credit_service
        self.knowledge = knowledge
        self.stream = stream
        self.notifications = notifications
        self.settings = settings
        self.embed = embed


async def execute(
    run_id: uuid.UUID, collaborators: RunCollaborators, *, resumable: bool = False
) -> None:
    """The worker job body: plan, batch until satisfied or bound, synthesise, settle.

    **Resumable from a checkpoint** (founder, 2026-10-13; §12.3's "durable, resumable"). A run
    redelivered after a crash, a deploy or a retried attempt reads its own checkpoint and
    continues from the batch after the last one it completed: the plan is not re-asked, no
    completed batch is re-run, and the calls it had already made are re-seeded so the eventual
    settlement prices them exactly once (§18.6) rather than losing them. `resumable` is true
    while ARQ still has an attempt left; on the last attempt a failure takes the terminal path
    below, so a run that cannot recover does not sit `running` forever.

    Idempotent against a redelivery that finds the run already terminal: a `completed` or
    `cancelled` run with an open hold is settled from its checkpoint, and a `failed` one is
    released — the two ways a crash between the work and its closing bookkeeping is repaired —
    and a run whose hold is already closed is left alone (§24.3).
    """
    settings = collaborators.settings
    moment = datetime.now(UTC)

    async with collaborators.database.session() as session:
        # Locked for the `queued` → `running` move: the cancel route takes the same lock to
        # decide whether a still-queued run is its to release, so exactly one side does.
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None:
            return
        user = await session.get(User, run.user_id)
        if user is None or run.reservation_id is None:  # pragma: no cover — invariant
            return
        # Read back from the ledger rather than rebuilt from the run row: only the ledger
        # records whether purchased credits paid for this, and a refund has to return them
        # there — rebuilt with `from_overage=False`, an overage-funded run's refund landed
        # in the rolling window, a purchase silently converted into an allowance.
        reservation = await reservation_for(session, run.reservation_id)
        subscription = await resolve_subscription(session, run.user_id)
        # The two terminal redeliveries close **in this session**, not through `_settle` /
        # `_release` / `_clear_checkpoint`: those helpers each open a session of their own, and
        # nesting one inside the transaction that holds the run's lock starved the connection
        # pool and hung rather than settling (founder, 2026-10-13).
        if run.status in (DeepResearchStatus.COMPLETED, DeepResearchStatus.CANCELLED):
            # The work is done and the report (or the cancellation) stands; what a crash may
            # have interrupted is only the settlement, finished here from the checkpoint's
            # calls — the same charge the run's own flow would have made. Idempotent: a run
            # already settled has no open hold, so a redelivery returns at once.
            if reservation is not None:
                kept = ResearchCheckpoint.load(run.checkpoint)
                await collaborators.credits.settle(
                    session,
                    subscription,
                    reservation=reservation,
                    calls=kept.calls if kept is not None else (),
                    at=moment,
                )
                if run.checkpoint is not None:
                    run.checkpoint = None
                    await session.flush()
            return
        if run.status is DeepResearchStatus.FAILED:
            if reservation is not None:
                # A failure whose release a crash interrupted, finished from the checkpoint the
                # run kept — the calls it made are still nowhere in the ledger, so without them
                # the register would lose what the run cost.
                kept = ResearchCheckpoint.load(run.checkpoint)
                await collaborators.credits.release(
                    session,
                    subscription,
                    reservation=reservation,
                    calls=kept.calls if kept is not None else (),
                    at=moment,
                )
                if run.checkpoint is not None:
                    run.checkpoint = None
                    await session.flush()
            return
        if reservation is None:
            # Closed already — settled or released by whoever closed it — so there is
            # nothing left to charge this run against, and running it would be unpaid work.
            run.status = DeepResearchStatus.FAILED
            run.stop_reason = DeepResearchStopReason.FAILED
            run.finished_at = moment
            await session.flush()
            return
        run.status = DeepResearchStatus.RUNNING
        if run.started_at is None:
            run.started_at = moment
        await session.flush()
        user_id = run.user_id
        thread_id = run.thread_id
        # Read as the run starts rather than when it was requested: a report lands where the
        # thread is *now*, so a thread shared since the request is a group's report (§16.5).
        thread = await session.get(Thread, thread_id)
        shared = thread is not None and thread.shared_thread_id is not None
        query = run.query
        language = user.preferred_language
        university_id = user.university_id
        major_id = user.major_id
        # The dial the hold was computed at, not the student's current one: a change between the
        # request and this attempt must not make the run serve an intensity its whole hold does
        # not cover (founder, 2026-10-13). A run written before this column falls back to the
        # live dial, which is the behaviour it always had.
        dial = (
            ReasoningTemperature(run.reasoning_temperature)
            if run.reasoning_temperature is not None
            else user.reasoning_default
        )
        checkpoint = ResearchCheckpoint.load(run.checkpoint)
        # The conversation that travels with the request (§12.2): the thread's own recent
        # messages, region C and nothing else — no memory, no private profile, and no widening
        # of what a shared thread's search may read (`eulen/agent/context`).
        context = await agent_context.conversation(
            session, thread_id, author_id=user_id, limit=settings.agent_context_max_messages
        )

    turn = MeteredTurn(
        client=collaborators.client,
        structured=collaborators.structured,
        admission=collaborators.admission,
        metering=collaborators.credits,
        database=collaborators.database,
        subscription=subscription,
        reservation=reservation,
    )
    turn.enable_steps(
        protected=synthesis_reserve(collaborators.credits, collaborators.client, dial, moment)
    )

    transcript: tuple[WireMessage, ...] = (region_a(language), *context, WireMessage.user(query))
    if checkpoint is not None:
        # Re-seat the calls the earlier attempt already made, so the settlement that closes
        # this run prices them exactly once and to the payer each already had (§18.6, §18.9):
        # they were never written to the ledger — model calls are priced only at settlement —
        # so losing them would leave the student undercharged, and re-seating them as the
        # `Turn`'s own would turn a citation regeneration into the student's cost.
        turn.restore(checkpoint.calls)
        stats = checkpoint.restore_statistics(query, language=language.value)
        budget = checkpoint.restore_budget()
        plan = DeepResearchPlan(angles=list(checkpoint.angles) or [query])
        batch_transcript = list(checkpoint.transcript) or list(transcript)
        completed = checkpoint.batches_completed
        stop_reason: DeepResearchStopReason | None = (
            DeepResearchStopReason(checkpoint.stop_reason)
            if checkpoint.stop_reason is not None
            else None
        )
        planned = checkpoint.planned
    else:
        stats = new_statistics(query, language=language.value)
        budget = ResearchBudget(
            queries_remaining=settings.deep_research_query_budget,
            results_remaining=settings.deep_research_search_result_budget,
            characters_remaining=settings.deep_research_output_character_budget,
        )
        plan = DeepResearchPlan(angles=[query])
        batch_transcript = list(transcript)
        completed = 0
        stop_reason = None
        planned = False

    weights = _stop_weights(settings, arabic=stats.arabic)
    message_id: uuid.UUID | None = None
    completed_run = False

    try:
        # No action may outlive its hold (`admitted_work_ceiling`): one still working when
        # `release_stranded` reached it would have its credits returned under it. Running
        # out is a provider failure like any other, closed by the handler below.
        async with asyncio.timeout(
            collaborators.credits.seconds_left(reservation, datetime.now(UTC))
        ):
            if stop_reason is None and not planned:
                planning_request = _planning_request(language, query, dial, context)
                try:
                    planned_result = await turn.parse(planning_request, DeepResearchPlan)
                    if planned_result.value.angles:
                        plan = planned_result.value
                except InferenceError:
                    logger.warning(
                        "Deep Research planning call failed; continuing unplanned", exc_info=True
                    )
                planned = True
                await _record_progress(
                    collaborators,
                    run_id,
                    plan=plan.model_dump(mode="json"),
                    checkpoint=_checkpoint_of(
                        completed,
                        planned=True,
                        plan=plan,
                        stop_reason=None,
                        transcript=batch_transcript,
                        budget=budget,
                        stats=stats,
                        turn=turn,
                    ),
                )

            if stop_reason is None:
                search_context = SearchContext(
                    user_id=user_id,
                    shared=shared,
                    language=language.value,
                    university_id=university_id,
                    major_id=major_id,
                    rung_ceiling=collaborators.knowledge.rung_ceiling,
                    descent_seconds=collaborators.knowledge.descent_seconds,
                    embed=collaborators.embed,
                    reservation_id=reservation.id,
                    record=turn.record_call,
                )
                tools = ToolRunSet(
                    (
                        build_search_tool(
                            collaborators.knowledge, context=search_context, budget=budget
                        ),
                    )
                )
                stop_reason, completed = await _batches(
                    collaborators,
                    turn,
                    run_id=run_id,
                    query=query,
                    plan=plan,
                    budget=budget,
                    stats=stats,
                    weights=weights,
                    batch_transcript=batch_transcript,
                    tools=tools,
                    settings=settings,
                    dial=dial,
                    start=completed + 1,
                    weights_threshold=weights.threshold,
                )

            if stop_reason is DeepResearchStopReason.CANCELLED:
                await _finish(
                    collaborators.database,
                    run_id=run_id,
                    status=DeepResearchStatus.CANCELLED,
                    stop_reason=stop_reason,
                    message_id=None,
                )
                # The checkpoint is **not** cleared here: the settlement at the end of the run
                # reads it if a crash interrupts this attempt between here and there, so a
                # cancelled run's calls are still priced (the tail clears it once settled).
                # A terminal event, so a follower learns the run ended rather than waiting for a
                # report that is not coming (founder, 2026-10-13).
                await collaborators.stream.publish(str(run_id), cancelled(target_id=str(run_id)))
            else:
                turn.release_protection()
                message_id = await _write_report(
                    turn,
                    collaborators=collaborators,
                    run_id=run_id,
                    transcript=transcript,
                    passages_gathered=tuple(budget.gathered.values()),
                    dial=dial,
                    thread_id=thread_id,
                    author=user_id,
                    title=query,
                )
                if message_id is None:
                    # The student cancelled while the report was being written: the report is not
                    # delivered, and the calls made are settled as the cancelled run's (§12.3).
                    await _finish(
                        collaborators.database,
                        run_id=run_id,
                        status=DeepResearchStatus.CANCELLED,
                        stop_reason=DeepResearchStopReason.CANCELLED,
                        message_id=None,
                    )
                    await collaborators.stream.publish(
                        str(run_id), cancelled(target_id=str(run_id))
                    )
                else:
                    await _finish(
                        collaborators.database,
                        run_id=run_id,
                        status=DeepResearchStatus.COMPLETED,
                        stop_reason=stop_reason,
                        message_id=message_id,
                    )
                    completed_run = True
                    await collaborators.stream.publish(
                        str(run_id), done(message_id=str(message_id))
                    )

    except BaseException:
        logger.exception("Deep Research run failed", extra={"deep_research_run_id": str(run_id)})
        if not completed_run:
            if resumable:
                # Leave the run `running` with its checkpoint and re-raise: ARQ redelivers it,
                # and the redelivery resumes from where this attempt stopped instead of starting
                # over (§24.3). The hold stays open across the retries; the last attempt takes
                # the terminal path below.
                await collaborators.stream.publish(
                    str(run_id), error(errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
                )
                raise
            await _finish(
                collaborators.database,
                run_id=run_id,
                status=DeepResearchStatus.FAILED,
                stop_reason=DeepResearchStopReason.FAILED,
                message_id=None,
            )
            await collaborators.stream.publish(
                str(run_id), error(errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
            )
            # Failed on Eulen's or the provider's side: nothing is charged, and what the run
            # had cost is recorded as Eulen's (§20.5).
            await _release(collaborators, subscription, turn.reservation, calls=turn.recorded)
            # **After the release, never before.** The checkpoint is where the run's calls are
            # for the redelivery that finds a `failed` run with an open hold; clearing it first
            # would leave that path nothing to price and drop the run's cost out of the register.
            await _clear_checkpoint(collaborators.database, run_id)
            await collaborators.notifications.publish(str(user_id), done(message_id=str(run_id)))
        raise

    await _settle(collaborators, subscription, turn.reservation, calls=turn.recorded)
    await _clear_checkpoint(collaborators.database, run_id)
    await collaborators.notifications.publish(str(user_id), done(message_id=str(run_id)))


def _checkpoint_of(
    batches_completed: int,
    *,
    planned: bool,
    plan: DeepResearchPlan,
    stop_reason: DeepResearchStopReason | None,
    transcript: list[WireMessage],
    budget: ResearchBudget,
    stats: RunTermStatistics,
    turn: MeteredTurn,
) -> ResearchCheckpoint:
    """The run's state at this instant, as a checkpoint (§12.3, founder 2026-10-13)."""
    return ResearchCheckpoint.of(
        batches_completed=batches_completed,
        planned=planned,
        angles=plan.angles,
        stop_reason=None if stop_reason is None else stop_reason.value,
        transcript=transcript,
        budget=budget,
        stats=stats,
        calls=turn.recorded,
    )


async def _batches(
    collaborators: RunCollaborators,
    turn: MeteredTurn,
    *,
    run_id: uuid.UUID,
    query: str,
    plan: DeepResearchPlan,
    budget: ResearchBudget,
    stats: RunTermStatistics,
    weights: StopWeights,
    batch_transcript: list[WireMessage],
    tools: ToolRunSet,
    settings: AppSettings,
    dial: ReasoningTemperature,
    start: int,
    weights_threshold: float,
) -> tuple[DeepResearchStopReason, int]:
    """Run the research batches from `start`, checkpointing after each (§12.3).

    Returns the reason the loop ended and the number of the last batch it completed. The stop
    reason is written to the checkpoint too, before the synthesis — so a crash inside the
    report does not re-enter this loop and spend one more batch, and a resumed attempt goes
    straight to writing the report from what was gathered.
    """
    stop_reason = DeepResearchStopReason.BATCH_CEILING
    completed = start - 1
    for batch_number in range(start, settings.deep_research_batch_ceiling + 1):
        if await _cancelled(collaborators.database, run_id):
            stop_reason = DeepResearchStopReason.CANCELLED
            break

        angles = ", ".join(plan.angles) if plan.angles else query
        batch_transcript.append(WireMessage.user(BATCH_INSTRUCTION_TEMPLATE.format(angles=angles)))
        try:
            result: ToolLoopResult = await run_tool_loop(
                turn,
                messages=tuple(batch_transcript),
                purpose=Purpose.DEEP_RESEARCH_PLAN,
                effort=effort_for(Purpose.DEEP_RESEARCH_PLAN, dial),
                tools=tools,
                call_ceiling=settings.deep_research_tool_call_ceiling,
                default_timeout_seconds=settings.tool_call_timeout_seconds,
            )
        except HoldExhaustedError:
            # The student's budget cannot hold another round: the research ends here and the
            # report is written from what was found (§12.3, §18.5). The instruction appended
            # above is dropped so a resume does not replay it.
            batch_transcript.pop()
            stop_reason = DeepResearchStopReason.CREDIT_CEILING
            break
        batch_transcript.extend(result.messages)
        batch_transcript.append(WireMessage.assistant(result.final.message.content))

        new_documents = [
            message.content
            for message in result.messages
            if message.role.value == "tool" and message.content
        ]
        stats.observe_batch(new_documents)
        confidence = stats.confidence(weights)
        completed = batch_number

        await _record_progress(
            collaborators,
            run_id,
            batches_completed=batch_number,
            confidence=Decimal(str(round(confidence, 5))),
            checkpoint=_checkpoint_of(
                batch_number,
                planned=True,
                plan=plan,
                stop_reason=None,
                transcript=batch_transcript,
                budget=budget,
                stats=stats,
                turn=turn,
            ),
        )
        await collaborators.stream.publish(
            str(run_id),
            research_progress(batches_completed=batch_number, confidence=confidence),
        )

        if confidence >= weights_threshold:
            stop_reason = DeepResearchStopReason.SATURATED
            break

    await _record_progress(
        collaborators,
        run_id,
        checkpoint=_checkpoint_of(
            completed,
            planned=True,
            plan=plan,
            stop_reason=stop_reason,
            transcript=batch_transcript,
            budget=budget,
            stats=stats,
            turn=turn,
        ),
    )
    return stop_reason, completed


async def _settle(
    collaborators: RunCollaborators,
    subscription: Subscription,
    reservation: Reservation,
    *,
    calls: tuple[Recorded, ...],
) -> None:
    """Close a run's hold at exactly what its student lines cost (§18.6)."""
    async with collaborators.database.session() as session:
        await collaborators.credits.settle(
            session,
            subscription,
            reservation=reservation,
            calls=calls,
            at=datetime.now(UTC),
        )


async def _release(
    collaborators: RunCollaborators,
    subscription: Subscription,
    reservation: Reservation,
    *,
    calls: tuple[Recorded, ...],
) -> None:
    """Release a run's hold whole and record what it had cost as Eulen's (§18.5, §20.5, §18.9).

    `calls` is every call the run made. They must be handed over because the ledger does not
    hold them yet — a model call is priced only at settlement — so a release that named none of
    them would refund the hold and leave the run's real cost out of the register entirely. A
    retrieval rung's own lines are re-attributed by `ledger.release` itself, which is the one
    moment a line's payer changes (a failed action's student line becomes Eulen's)."""
    async with collaborators.database.session() as session:
        await collaborators.credits.release(
            session,
            subscription,
            reservation=reservation,
            calls=calls,
            at=datetime.now(UTC),
        )


async def _clear_checkpoint(database: Database, run_id: uuid.UUID) -> None:
    """Drop a run's checkpoint once it is closed: a finished run has nothing to resume."""
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is not None and run.checkpoint is not None:
            run.checkpoint = None
            await session.flush()


async def _record_progress(
    collaborators: RunCollaborators,
    run_id: uuid.UUID,
    *,
    checkpoint: ResearchCheckpoint | None = None,
    **fields: object,
) -> None:
    """Write a run's progress and its checkpoint in one transaction (§12.3).

    The batch's own record and the state a resume reads are the same write, so they cannot
    disagree: a checkpoint that says three batches completed is written with the row that says
    three batches completed.
    """
    values = dict(fields)
    if checkpoint is not None:
        values["checkpoint"] = checkpoint.dump()
    async with collaborators.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is not None:
            for name, value in values.items():
                setattr(run, name, value)
            await session.flush()


async def _cancelled(database: Database, run_id: uuid.UUID) -> bool:
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        return run is not None and run.status == DeepResearchStatus.CANCELLED


async def _write_report(
    turn: MeteredTurn,
    *,
    collaborators: RunCollaborators,
    run_id: uuid.UUID,
    transcript: tuple[WireMessage, ...],
    passages_gathered: tuple[Passage, ...],
    dial: ReasoningTemperature,
    thread_id: uuid.UUID,
    author: uuid.UUID,
    title: str,
) -> uuid.UUID | None:
    """§12.3's final pass, §10.12's citation guarantee applied to the whole run's report, and the
    report published as the thread's next assistant message — **crash-safe and idempotent**
    (founder, 2026-10-13).

    Every model call the report needs — the synthesis and any citation regeneration — is written
    to the run's checkpoint as soon as it returns, and the calls made travel with it, so a
    redelivery after a crash reuses the text instead of spending the call again and the settlement
    prices every call exactly once (§18.6). Delivery is idempotent: the message and the run's
    `message_id` are written in one transaction (`_deliver`), so a crash between the model and the
    thread cannot produce a second report.

    Returns `None` when the student cancelled while the report was being written: the work
    performed is still settled as theirs (§12.3), but the report is not put in front of them.
    """
    rendered = passages.block(list(passages_gathered))
    body = rendered if rendered is not None else "No passages were retrieved."
    base = (*transcript, WireMessage.user(f"{body}\n\n{SYNTHESIS_INSTRUCTION}"))
    cited_chunk_ids = tuple(passage.chunk_id for passage in passages_gathered)
    async with collaborators.database.session() as session:
        chunks = await corpus.chunk_texts(session, cited_chunk_ids)

    checkpoint = await _load_checkpoint(collaborators.database, run_id)
    progress = checkpoint if checkpoint is not None else ResearchCheckpoint.blank()
    current = progress.report
    attempts = progress.report_attempts
    done = progress.report_done

    if current is None:
        request = InferenceRequest(
            messages=base,
            purpose=Purpose.DEEP_RESEARCH_SYNTHESIS,
            effort=effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, dial),
        )
        current = (await turn.complete(request)).message.content
        await _save_report(
            collaborators,
            run_id,
            progress,
            current=current,
            attempts=0,
            done=False,
            turn=turn,
        )

    while not done and attempts < MAX_CITATION_ATTEMPTS:
        verification = citation_rules.verify(current, list(passages_gathered), chunks)
        citation_rules.log_outcome(verification, attempt=attempts + 1)
        if verification.passed or attempts + 1 >= MAX_CITATION_ATTEMPTS:
            if not verification.passed:
                current = citation_rules.strip_all(current)
            await _save_report(
                collaborators,
                run_id,
                progress,
                current=current,
                attempts=attempts + 1,
                done=True,
                turn=turn,
            )
            break
        corrective = InferenceRequest(
            messages=(
                *base,
                WireMessage.assistant(current),
                WireMessage.user(citation_rules.CORRECTIVE_INSTRUCTION),
            ),
            purpose=Purpose.DEEP_RESEARCH_SYNTHESIS,
            effort=effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, dial),
        )
        try:
            # Eulen's own error to correct, so Eulen's cost (§18.9 Group B) — made only while
            # the student's absorbed budget can cover it.
            current = (
                await turn.complete(corrective, absorbed=AbsorbedCause.CITATION_REGENERATION)
            ).message.content
        except InferenceError:
            current = citation_rules.strip_all(current)
            await _save_report(
                collaborators,
                run_id,
                progress,
                current=current,
                attempts=attempts + 1,
                done=True,
                turn=turn,
            )
            break
        attempts += 1
        await _save_report(
            collaborators,
            run_id,
            progress,
            current=current,
            attempts=attempts,
            done=False,
            turn=turn,
        )

    # The citations the **final** text carries, re-derived from it — a local check, no model call.
    # Re-deriving rather than carrying the last verification's result keeps a stripped report from
    # recording citations its own text no longer holds, and is exactly what a resumed attempt needs
    # when the citation loop is already behind it.
    checked = citation_rules.verify(current, list(passages_gathered), chunks).citations
    return await _deliver(
        collaborators,
        run_id=run_id,
        thread_id=thread_id,
        author=author,
        content=current,
        citations=checked,
        title=title,
    )


async def _save_report(
    collaborators: RunCollaborators,
    run_id: uuid.UUID,
    checkpoint: ResearchCheckpoint,
    *,
    current: str,
    attempts: int,
    done: bool,
    turn: MeteredTurn,
) -> None:
    """Write the report stage's progress onto the run's checkpoint (founder, 2026-10-13).

    Every call made so far travels with it — the report's included, and each with the payer it
    already had — so a resumed attempt settles them exactly once (§18.6) and never re-spends a
    call whose result is already here.
    """
    updated = checkpoint.with_report(
        report=current, attempts=attempts, done=done, calls=turn.recorded
    )
    async with collaborators.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is not None:
            run.checkpoint = updated.dump()
            await session.flush()


async def _load_checkpoint(database: Database, run_id: uuid.UUID) -> ResearchCheckpoint | None:
    """The run's checkpoint as it stands, read fresh.

    The batch phase and the report stage write it in separate transactions, so a copy carried
    across them would resume the report from the wrong place.
    """
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        return ResearchCheckpoint.load(run.checkpoint if run is not None else None)


async def _deliver(
    collaborators: RunCollaborators,
    *,
    run_id: uuid.UUID,
    thread_id: uuid.UUID,
    author: uuid.UUID,
    content: str,
    citations: tuple[citation_rules.Citation, ...],
    title: str,
) -> uuid.UUID | None:
    """Put the report in the thread once, and record that it landed (§12.3, founder 2026-10-13).

    The message and the run's `message_id` are written in one transaction, so a crash between them
    cannot leave a delivered report the run does not know about — which would be delivered again —
    nor a recorded id for a message that rolled back. A run that already carries a `message_id`
    returns it without writing a second message, and a run the student cancelled in the meantime
    returns `None`: the report is not put in front of them, though the work done is charged.

    **Delivered to its payer** (`chat.service.deliver`, §16.5.1): where the student has lost access
    to the thread since starting the run, the report lands in their own copy of it rather than where
    they can no longer read it. `title` names a thread made for it only when there is no copy to
    land in.
    """
    async with collaborators.database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None or run.status is DeepResearchStatus.CANCELLED:
            return None
        if run.message_id is not None:
            return run.message_id
        message = await chat_service.deliver(
            session, thread_id, author=author, content=content, title=title
        )
        for citation in citations:
            if citation.chunk_id is None:
                continue
            session.add(
                MessageCitation(
                    message_id=message.id,
                    chunk_id=citation.chunk_id,
                    quote=citation.quote,
                    char_start=citation.char_start,
                    char_end=citation.char_end,
                    page=citation.page,
                    verified=citation.verified,
                )
            )
        run.message_id = message.id
        await session.flush()
        return message.id


async def _finish(
    database: Database,
    *,
    run_id: uuid.UUID,
    status: DeepResearchStatus,
    stop_reason: DeepResearchStopReason,
    message_id: uuid.UUID | None,
) -> None:
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None:
            return
        if (
            run.status
            in (
                DeepResearchStatus.COMPLETED,
                DeepResearchStatus.CANCELLED,
                DeepResearchStatus.FAILED,
            )
            and run.status != status
        ):
            # A terminal state somebody else already took — above all a student's cancel, which
            # locks this same row — is never overwritten by the attempt that was still finishing.
            # The transition that happened first is the one that stands.
            return
        run.status = status
        run.stop_reason = stop_reason
        run.finished_at = datetime.now(UTC)
        if message_id is not None:
            run.message_id = message_id
        await session.flush()


__all__ = [
    "BATCH_INSTRUCTION_TEMPLATE",
    "PLANNING_INSTRUCTION",
    "SYNTHESIS_INSTRUCTION",
    "DeepResearchPlan",
    "RunCollaborators",
    "execute",
    "opening_hold",
    "start",
    "synthesis_reserve",
]
