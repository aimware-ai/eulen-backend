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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors
from eulen.accounts.credits import CreditService, refusal_error
from eulen.accounts.entitlements import DeepResearchAccess, entitlements_for, permits
from eulen.accounts.ledger import Purpose, reservation_for
from eulen.accounts.metering import AbsorbedCause, Action
from eulen.accounts.models import Language, ReasoningTemperature, User
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent.models import DeepResearchRun, DeepResearchStatus, DeepResearchStopReason
from eulen.agent.research_tools import EmbedFn, ResearchBudget, SearchContext, build_search_tool
from eulen.agent.stopcondition import StopWeights, new_statistics
from eulen.agent.toolloop import ToolLoopResult, ToolRunSet, run_tool_loop
from eulen.chat import service as chat_service
from eulen.chat.models import MessageCitation, Thread
from eulen.chat.streaming import (
    GenerationStream,
    NotificationStream,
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
from eulen.inference.reasoning import ReasoningEffort, effort_for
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
    """How many Deep Research runs this student has drawn on in the trailing window (§12.4).

    A run the student got value from — one that completed, or one they cancelled themselves —
    counts. A run that **failed on Eulen's or the provider's side** does not (founder,
    2026-10-13): a dispatch that errored, a deploy that closed the run, or a provider outage
    is not a use of the capability, and letting a bad provider day burn the whole of Mach's
    allowance charged the student for Eulen's fault. Every other status counts, including a
    run still in flight, so a burst of concurrent starts cannot each read a count below the
    cap — the count is taken under the student's own row lock (`start`).
    """
    found = await session.execute(
        select(DeepResearchRun).where(
            DeepResearchRun.user_id == user_id,
            DeepResearchRun.created_at >= since,
            DeepResearchRun.status != DeepResearchStatus.FAILED,
        )
    )
    return len(found.scalars().all())


def _planning_request(language: Language, query: str, effort: ReasoningEffort) -> InferenceRequest:
    return InferenceRequest(
        messages=(
            region_a(language),
            WireMessage.user(query),
            WireMessage.user(PLANNING_INSTRUCTION),
        ),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=effort,
    )


def synthesis_reserve(
    metering: CreditService,
    client: InferenceClient,
    effort: ReasoningEffort,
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
        effort=effort,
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
) -> Decimal:
    """What a run holds to start: its plan, its first research round, and its report.

    The first round reads what the plan read plus one instruction, so it is bounded by the
    plan's own prompt. Held at start so an admitted run always researches at least once and
    always reports; every round after it is held as it comes (`Turn.enable_steps`).
    """
    plan_effort = effort_for(Purpose.DEEP_RESEARCH_PLAN, dial)
    synthesis_effort = effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, dial)
    plan = request_bound(metering, client, _planning_request(language, query, plan_effort), at)
    return hold_credits(
        usd_of(plan * 2 + synthesis_reserve(metering, client, synthesis_effort, at))
    )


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
    idempotency_key: str | None = None,
    now: datetime | None = None,
) -> DeepResearchRun:
    """§12.2's one entry point for both doors: refuse, hold, then open the run.

    Refuses in this order, each a distinct honest reason (§26.3): unconfirmed, then
    not entitled, then Mach's own rolling allowance, then the general pool's own
    admission. Nothing expensive happens before the last of these — the hold is the
    first thing that can cost anything.

    **A retried request with the same `idempotency_key` is the same run** (§26.3): a
    double-click, or a client that resends after a dropped response, finds the run it
    already started and is handed it back — no second reservation, no second run. The
    key is looked up before the entitlement and cap checks and before any hold, so the
    retry is cheap; the unique `(user_id, idempotency_key)` constraint is what makes two
    genuinely concurrent requests resolve to one run rather than two.
    """
    if not confirmed:
        raise errors.confirmation_required()

    if idempotency_key is not None:
        # The student's own row, locked before the key is looked up, so two retries that
        # arrive at once serialise: the second waits for the first's run to commit and finds
        # it, rather than both missing it and racing the unique constraint to a `500`. The
        # same row the Mach cap locks below, taken once.
        await session.execute(select(User.id).where(User.id == user.id).with_for_update())
        existing = (
            (
                await session.execute(
                    select(DeepResearchRun).where(
                        DeepResearchRun.user_id == user.id,
                        DeepResearchRun.idempotency_key == idempotency_key,
                    )
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            return existing

    moment = now if now is not None else datetime.now(UTC)
    entitlements = entitlements_for(subscription)
    if not permits(entitlements, Action.DEEP_RESEARCH):
        raise errors.not_entitled()

    if entitlements.deep_research is DeepResearchAccess.LIMITED:
        window_start = moment - timedelta(days=5)
        # The student's own row, locked while the rolling count is taken, so two starts
        # racing for the last of Mach's allowance serialise rather than both reading a
        # count below the cap and both opening a run past it. The same pattern
        # `study_groups.create_group` uses to count an owner's groups under a lock.
        await session.execute(select(User.id).where(User.id == user.id).with_for_update())
        if (
            await _mach_runs_in_window(session, user.id, since=window_start)
            >= settings.deep_research_mach_run_cap_per_5d
        ):
            raise errors.deep_research_allowance_exhausted()

    dial = user.reasoning_default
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
            dial=dial,
            at=moment,
        ),
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    run = DeepResearchRun(
        user_id=user.id,
        thread_id=thread_id,
        status=DeepResearchStatus.QUEUED,
        query=query,
        # The effort the hold above was taken at, stored so `execute` runs the rounds and the
        # report at the same one rather than at whatever the dial has since become (§18.5).
        reasoning_effort=effort_for(Purpose.DEEP_RESEARCH_PLAN, dial).value,
        idempotency_key=idempotency_key,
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


async def execute(run_id: uuid.UUID, collaborators: RunCollaborators) -> None:
    """The worker job body: plan, batch until satisfied or bound, synthesise, settle.

    Idempotent against a redelivery that finds the run already terminal — §24.3
    assumes at-least-once execution, and a run that has already reached `completed`,
    `cancelled` or `failed` is not re-run.
    """
    settings = collaborators.settings

    async with collaborators.database.session() as session:
        # Locked for the `queued` → `running` move: the cancel route takes the same lock to
        # decide whether a still-queued run is its to release, so exactly one side does.
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None or run.status not in (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING):
            return
        user = await session.get(User, run.user_id)
        if user is None or run.reservation_id is None:  # pragma: no cover — invariant
            return
        # Read back from the ledger rather than rebuilt from the run row: only the ledger
        # records whether purchased credits paid for this, and a refund has to return them
        # there — rebuilt with `from_overage=False`, an overage-funded run's refund landed
        # in the rolling window, a purchase silently converted into an allowance.
        reservation = await reservation_for(session, run.reservation_id)
        if reservation is None:
            # Closed already — settled or released by whoever closed it — so there is
            # nothing left to charge this run against, and running it would be unpaid work.
            run.status = DeepResearchStatus.FAILED
            run.stop_reason = DeepResearchStopReason.FAILED
            run.finished_at = datetime.now(UTC)
            await session.flush()
            return
        subscription = await resolve_subscription(session, run.user_id)
        run.status = DeepResearchStatus.RUNNING
        run.started_at = datetime.now(UTC)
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
        # The effort the run was admitted at, from its own row: the plan, the rounds and the
        # report all run at it, so a dial raised between start and execution cannot spend past
        # the hold the run took (§18.5). A run created before the column existed has none, and
        # falls back to the dial exactly as it did then.
        effort = (
            ReasoningEffort(run.reasoning_effort)
            if run.reasoning_effort is not None
            else effort_for(Purpose.DEEP_RESEARCH_PLAN, user.reasoning_default)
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
        protected=synthesis_reserve(
            collaborators.credits, collaborators.client, effort, datetime.now(UTC)
        )
    )

    stats = new_statistics(query, language=language.value)
    weights = _stop_weights(settings, arabic=stats.arabic)
    stop_reason = DeepResearchStopReason.BATCH_CEILING
    plan = DeepResearchPlan(angles=[query])
    budget = ResearchBudget(
        queries_remaining=settings.deep_research_query_budget,
        results_remaining=settings.deep_research_search_result_budget,
        characters_remaining=settings.deep_research_output_character_budget,
    )

    try:
        # No action may outlive its hold (`admitted_work_ceiling`): one still working when
        # `release_stranded` reached it would have its credits returned under it. Running
        # out is a provider failure like any other, closed by the handler below.
        async with asyncio.timeout(
            collaborators.credits.seconds_left(reservation, datetime.now(UTC))
        ):
            transcript: tuple[WireMessage, ...] = (region_a(language), WireMessage.user(query))

            planning_request = _planning_request(language, query, effort)
            try:
                planned = await turn.parse(planning_request, DeepResearchPlan)
                if planned.value.angles:
                    plan = planned.value
            except InferenceError:
                logger.warning(
                    "Deep Research planning call failed; continuing unplanned", exc_info=True
                )

            await _update_run(collaborators.database, run_id, plan=plan.model_dump(mode="json"))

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
                (build_search_tool(collaborators.knowledge, context=search_context, budget=budget),)
            )

            batch_transcript = list(transcript)
            # One repeat guard for the whole run, not one per batch: a search the model made
            # in an earlier batch must not be re-run, and re-charged, in a later one.
            seen: set[tuple[str, str]] = set()
            for batch_number in range(1, settings.deep_research_batch_ceiling + 1):
                if await _cancelled(collaborators.database, run_id):
                    stop_reason = DeepResearchStopReason.CANCELLED
                    break

                angles = ", ".join(plan.angles) if plan.angles else query
                batch_transcript.append(
                    WireMessage.user(BATCH_INSTRUCTION_TEMPLATE.format(angles=angles))
                )
                try:
                    result: ToolLoopResult = await run_tool_loop(
                        turn,
                        messages=tuple(batch_transcript),
                        purpose=Purpose.DEEP_RESEARCH_ROUND,
                        effort=effort,
                        tools=tools,
                        call_ceiling=settings.deep_research_tool_call_ceiling,
                        default_timeout_seconds=settings.tool_call_timeout_seconds,
                        seen=seen,
                    )
                except HoldExhaustedError:
                    # The student's budget cannot hold another round: the research ends here
                    # and the report is written from what was found (§12.3, §18.5).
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

                await _update_run(
                    collaborators.database,
                    run_id,
                    batches_completed=batch_number,
                    confidence=Decimal(str(round(confidence, 5))),
                )
                await collaborators.stream.publish(
                    str(run_id),
                    research_progress(batches_completed=batch_number, confidence=confidence),
                )

                if confidence >= weights.threshold:
                    stop_reason = DeepResearchStopReason.SATURATED
                    break
            else:
                stop_reason = DeepResearchStopReason.BATCH_CEILING

            if stop_reason is DeepResearchStopReason.CANCELLED:
                await _finish(
                    collaborators.database,
                    run_id=run_id,
                    status=DeepResearchStatus.CANCELLED,
                    stop_reason=stop_reason,
                    message_id=None,
                )
            else:
                turn.release_protection()
                # The thread's sharing state is read once more before the report lands: a run
                # that started private and is now shared read the student's own uploads, so
                # its report goes to their private copy rather than in front of the group
                # (§16.5.1). A run that started shared never read them, so it delivers as
                # usual.
                deliver_privately = (not shared) and await _thread_shared(
                    collaborators.database, thread_id
                )
                message_id = await _synthesise_and_publish(
                    turn,
                    database=collaborators.database,
                    transcript=transcript,
                    passages_gathered=tuple(budget.gathered.values()),
                    effort=effort,
                    thread_id=thread_id,
                    author=user_id,
                    title=query,
                    deliver_privately=deliver_privately,
                )
                await _finish(
                    collaborators.database,
                    run_id=run_id,
                    status=DeepResearchStatus.COMPLETED,
                    stop_reason=stop_reason,
                    message_id=message_id,
                )
                await collaborators.stream.publish(str(run_id), done(message_id=str(message_id)))

    except BaseException:
        logger.exception("Deep Research run failed", extra={"deep_research_run_id": str(run_id)})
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
        # Failed on Eulen's or the provider's side: nothing is charged, and what the run had
        # cost is recorded as Eulen's (§20.5).
        async with collaborators.database.session() as session:
            await collaborators.credits.release(
                session,
                subscription,
                reservation=turn.reservation,
                calls=turn.recorded,
                vendor=turn.vendor_uses,
                at=datetime.now(UTC),
            )
        await collaborators.notifications.publish(str(user_id), done(message_id=str(run_id)))
        raise
    async with collaborators.database.session() as session:
        await collaborators.credits.settle(
            session,
            subscription,
            reservation=turn.reservation,
            calls=turn.recorded,
            vendor=turn.vendor_uses,
            at=datetime.now(UTC),
        )
    await collaborators.notifications.publish(str(user_id), done(message_id=str(run_id)))


async def _cancelled(database: Database, run_id: uuid.UUID) -> bool:
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        return run is not None and run.status == DeepResearchStatus.CANCELLED


async def _thread_shared(database: Database, thread_id: uuid.UUID) -> bool:
    """Whether the run's thread is shared through a study group *now* (§16.5.1).

    Read again at delivery, not only at the run's start: a thread shared while the run was
    in flight has to change where the report lands, or the report read private material into
    the group.
    """
    async with database.session() as session:
        thread = await session.get(Thread, thread_id)
        return thread is not None and thread.shared_thread_id is not None


async def _update_run(database: Database, run_id: uuid.UUID, **fields: object) -> None:
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is not None:
            for name, value in fields.items():
                setattr(run, name, value)
            await session.flush()


async def _synthesise_and_publish(
    turn: MeteredTurn,
    *,
    database: Database,
    transcript: tuple[WireMessage, ...],
    passages_gathered: tuple[Passage, ...],
    effort: ReasoningEffort,
    thread_id: uuid.UUID,
    author: uuid.UUID,
    title: str,
    deliver_privately: bool,
) -> uuid.UUID:
    """§12.3's final pass, §10.12's citation guarantee applied to the whole run's
    report, and the report published as the thread's next assistant message — at the tip
    of its active path, under the thread's lock, authored by the student who ran it.

    **Delivered to its payer** (`chat.service.deliver`, §16.5.1): where the student has
    lost access to the thread since starting the run, the report lands in their own copy
    of it rather than where they can no longer read it. `title` names a thread made for it
    only when there is no copy to land in."""
    rendered = passages.block(list(passages_gathered))
    body = rendered if rendered is not None else "No passages were retrieved."
    base = (*transcript, WireMessage.user(f"{body}\n\n{SYNTHESIS_INSTRUCTION}"))
    request = InferenceRequest(
        messages=base,
        purpose=Purpose.DEEP_RESEARCH_SYNTHESIS,
        effort=effort,
    )
    current = (await turn.complete(request)).message.content

    cited_chunk_ids = tuple(passage.chunk_id for passage in passages_gathered)
    async with database.session() as session:
        chunks = await corpus.chunk_texts(session, cited_chunk_ids)

    checked: tuple[citation_rules.Citation, ...] = ()
    for attempt in range(1, MAX_CITATION_ATTEMPTS + 1):
        verification = citation_rules.verify(current, list(passages_gathered), chunks)
        citation_rules.log_outcome(verification, attempt=attempt)
        checked = verification.citations
        if verification.passed:
            break
        if attempt == MAX_CITATION_ATTEMPTS:
            current = citation_rules.strip_all(current)
            break
        corrective = InferenceRequest(
            messages=(
                *base,
                WireMessage.assistant(current),
                WireMessage.user(citation_rules.CORRECTIVE_INSTRUCTION),
            ),
            purpose=Purpose.DEEP_RESEARCH_SYNTHESIS,
            effort=effort,
        )
        try:
            # Eulen's own error to correct, so Eulen's cost (§18.9 Group B) — made only
            # while the student's absorbed budget can cover it.
            current = (
                await turn.complete(corrective, absorbed=AbsorbedCause.CITATION_REGENERATION)
            ).message.content
        except InferenceError:
            current = citation_rules.strip_all(current)
            break

    async with database.session() as session:
        message = await chat_service.deliver(
            session,
            thread_id,
            author=author,
            content=current,
            title=title,
            private=deliver_privately,
        )
        for citation in checked:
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
        run = await session.get(DeepResearchRun, run_id)
        if run is not None:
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
