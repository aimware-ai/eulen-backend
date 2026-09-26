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
search calls, plus one synthesis pass over the accumulated bibliography. Priced as one
flat action weight (§18.3) but *settled* like every other call, from the real `usage`
every model call under the run's reservation reports (§18.6) — so what a run actually
costs is measured, never assumed, exactly as an ordinary turn is.

**KV cache effect:** each batch's own tool-calling loop appends only (§9.4,
`toolloop.py`); across batches, each batch's instruction is itself appended to the
growing, never-rewritten transcript.

---

**The stop condition is computed, never asked for** (§12.3, `stopcondition.py`) — no
model call decides when a run has read enough. **A hard batch ceiling and a hard
tool-call ceiling bound every run regardless of what the confidence signal says**
(§12.3).

**One reservation for the whole run, settled from real usage, always** (§18.5, §18.6).
A `Turn` is opened directly against the reservation `start` already took, rather than
through `MeteredInference.turn()`'s all-or-nothing settle-or-release, because
`credits.settle()` — given whatever `ModelCall`s the run actually made — already
produces the right number in every case: `Decimal(0)` settled (full refund) for a run
cancelled before its first call, and a real figure for one that made real, billable
calls before stopping. Completion, cancellation and failure all settle through the
same call (§12.3: "cancellation... settles the ledger against work actually done").

**Confirmation is a server-enforced precondition, not client courtesy** (§12.2).
`start` refuses outright, before any reservation, when `confirmed` is not `True`.
"""

from __future__ import annotations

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
from eulen.accounts.metering import Action
from eulen.accounts.models import ReasoningTemperature, User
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
from eulen.inference.metered import Turn as MeteredTurn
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
    (§12.4). Every run counts, including one that later failed or was cancelled — the
    allowance is about how many times the capability was drawn on, not how many
    finished cleanly."""
    found = await session.execute(
        select(DeepResearchRun).where(
            DeepResearchRun.user_id == user_id, DeepResearchRun.created_at >= since
        )
    )
    return len(found.scalars().all())


async def start(
    session: AsyncSession,
    *,
    user: User,
    subscription: Subscription,
    thread_id: uuid.UUID,
    query: str,
    confirmed: bool,
    credit_service: CreditService,
    settings: AppSettings,
    now: datetime | None = None,
) -> DeepResearchRun:
    """§12.2's one entry point for both doors: refuse, reserve, then open the run.

    Refuses in this order, each a distinct honest reason (§26.3): unconfirmed, then
    not entitled, then Mach's own rolling allowance, then the general pool's own
    admission. Nothing expensive happens before the last of these — the reservation is
    the first thing that can cost anything.
    """
    if not confirmed:
        raise errors.confirmation_required()

    moment = now if now is not None else datetime.now(UTC)
    entitlements = entitlements_for(subscription)
    if not permits(entitlements, Action.DEEP_RESEARCH):
        raise errors.not_entitled()

    if entitlements.deep_research is DeepResearchAccess.LIMITED:
        window_start = moment - timedelta(days=5)
        if (
            await _mach_runs_in_window(session, user.id, since=window_start)
            >= settings.deep_research_mach_run_cap_per_5d
        ):
            raise errors.deep_research_allowance_exhausted()

    admission = await credit_service.reserve(
        session, subscription, action=Action.DEEP_RESEARCH, now=moment
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    run = DeepResearchRun(
        user_id=user.id,
        thread_id=thread_id,
        status=DeepResearchStatus.QUEUED,
        query=query,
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
        dial = user.reasoning_default

    turn = MeteredTurn(
        client=collaborators.client,
        structured=collaborators.structured,
        admission=collaborators.admission,
        subscription=subscription,
        reservation=reservation,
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
        transcript: tuple[WireMessage, ...] = (region_a(language), WireMessage.user(query))

        planning_request = InferenceRequest(
            messages=(*transcript, WireMessage.user(PLANNING_INSTRUCTION)),
            purpose=Purpose.DEEP_RESEARCH_PLAN,
            effort=effort_for(Purpose.DEEP_RESEARCH_PLAN, dial),
        )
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
        )
        tools = ToolRunSet(
            (build_search_tool(collaborators.knowledge, context=search_context, budget=budget),)
        )

        batch_transcript = list(transcript)
        for batch_number in range(1, settings.deep_research_batch_ceiling + 1):
            if await _cancelled(collaborators.database, run_id):
                stop_reason = DeepResearchStopReason.CANCELLED
                break

            angles = ", ".join(plan.angles) if plan.angles else query
            batch_transcript.append(
                WireMessage.user(BATCH_INSTRUCTION_TEMPLATE.format(angles=angles))
            )
            result: ToolLoopResult = await run_tool_loop(
                turn,
                messages=tuple(batch_transcript),
                purpose=Purpose.DEEP_RESEARCH_PLAN,
                effort=effort_for(Purpose.DEEP_RESEARCH_PLAN, dial),
                tools=tools,
                call_ceiling=settings.deep_research_tool_call_ceiling,
                default_timeout_seconds=settings.tool_call_timeout_seconds,
            )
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
            if _estimated_credits_spent(turn) >= reservation.credits > 0:
                stop_reason = DeepResearchStopReason.CREDIT_CEILING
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
            message_id = await _synthesise_and_publish(
                turn,
                database=collaborators.database,
                transcript=transcript,
                passages_gathered=tuple(budget.gathered.values()),
                dial=dial,
                thread_id=thread_id,
                author=user_id,
                title=query,
            )
            await _finish(
                collaborators.database,
                run_id=run_id,
                status=DeepResearchStatus.COMPLETED,
                stop_reason=stop_reason,
                message_id=message_id,
            )
            await collaborators.stream.publish(str(run_id), done(message_id=str(message_id)))

    except Exception:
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
        raise
    finally:
        async with collaborators.database.session() as session:
            await collaborators.credits.settle(
                session,
                subscription,
                reservation=reservation,
                calls=turn.calls,
                at=datetime.now(UTC),
            )
        await collaborators.notifications.publish(str(user_id), done(message_id=str(run_id)))


async def _cancelled(database: Database, run_id: uuid.UUID) -> bool:
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        return run is not None and run.status == DeepResearchStatus.CANCELLED


async def _update_run(database: Database, run_id: uuid.UUID, **fields: object) -> None:
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        if run is not None:
            for name, value in fields.items():
                setattr(run, name, value)
            await session.flush()


def _estimated_credits_spent(turn: MeteredTurn) -> Decimal:
    """A running, conservative estimate of what this run has spent so far, from token
    counts alone — cheap enough to check every batch. It can only under-count relative
    to the eventual real settlement, never over-count and stop a run early that the
    ledger would still have afforded; the real figure always comes from `credits.settle`.
    """
    total_tokens = sum(
        call.input_tokens + call.cached_input_tokens + call.output_tokens for call in turn.calls
    )
    return Decimal(total_tokens) / Decimal(1500)


async def _synthesise_and_publish(
    turn: MeteredTurn,
    *,
    database: Database,
    transcript: tuple[WireMessage, ...],
    passages_gathered: tuple[Passage, ...],
    dial: ReasoningTemperature,
    thread_id: uuid.UUID,
    author: uuid.UUID,
    title: str,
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
        effort=effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, dial),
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
            effort=effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, dial),
        )
        try:
            current = (await turn.complete(corrective)).message.content
        except InferenceError:
            current = citation_rules.strip_all(current)
            break

    async with database.session() as session:
        message = await chat_service.deliver(
            session, thread_id, author=author, content=current, title=title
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
    "start",
]
