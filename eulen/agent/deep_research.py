"""Deep Research — a durable, resumable, cancellable job over the tool-calling loop
(§12).

## Model Experience

**Model-visible text:** `PLANNING_INSTRUCTION` (one structured call, appended after
region A and the triggering query, with `PLAN_SKILL_LEAD`, `services.skills.MENU` and its
selection rule where the student left a skill category free), `BATCH_INSTRUCTION_TEMPLATE`
(appended once per batch, naming the plan's angles), and `SYNTHESIS_INSTRUCTION` (the final
write-up call, carrying the run's research notes (`BRIEF_TEMPLATE`: the plan's angles and what
each round noted) and its whole deduplicated bibliography exactly as a grounded chat turn's
passage block does, behind the instructions of the skills the run follows).

**Token effect:** the largest single generation this backend produces — up to
`deep_research_batch_ceiling` batches, each a tool-calling loop whose searches are bounded by
the run's hidden budgets (`research_tools.py`), plus one synthesis pass over the accumulated
bibliography. Charged exactly what every call it made cost at catalogued prices (§18.6), like
an ordinary turn. The plan's skill choice adds 274 tokens to the planning call (measured with
`inference/tokens.py`, 2026-11-12), and each skill the run follows adds its body — 468 to 550
tokens — to the synthesis and its corrective regeneration only. The research notes add at most
`BRIEF_TOKENS` to the same two calls.

**KV cache effect:** each batch's own tool-calling loop appends only (§9.4,
`toolloop.py`); across batches, each batch's instruction is itself appended to the
growing, never-rewritten transcript. A run resumed from a checkpoint replays the stored
transcript verbatim, so the prefix a restarted worker sends is the one the run left.

---

**The stop condition is computed, never asked for** (§12.3, `stopcondition.py`) — no
model call decides when a run has read enough, and what it is computed from is the passages
the model was shown, never the scaffolding around them. **A hard batch ceiling and a hard
search allowance bound every run regardless of what the confidence signal says** (§12.3): a
run that cannot search any more stops with `SEARCH_CEILING`, which is not saturation.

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

## Durable, resumable, and settled once

**Every call is in the ledger when it completes** (`Turn.enable_write_ahead`), so an
interruption loses progress and never cost. **Every finished round is a checkpoint**
(`checkpoint.py`), written in the transaction that records it and fenced by the run's lease
(`runs.py`), so a run that is stopped — a deploy, a crash, a lost lease — is picked up again
by the next worker to claim it and continues from its last round, with its allowances, its
transcript and its evidence as they were. A transient failure is retried the same way (the
job is retried with backoff and resumes); only the **last** attempt, or running out of the
hold's lifetime, fails the run and refunds it.

**A run ends in exactly one transaction.** Delivering the report, marking the run complete and
settling its hold are one commit that re-reads the cancellation request under the row lock: a
run is completed *or* cancelled, never both, nothing is delivered after a Cancel was honoured,
and a job redelivered after the commit finds a terminal run and does nothing. A failure at
that point is not terminal: the draft is already checkpointed, so the retry delivers it
without another provider call.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Protocol

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors
from eulen.accounts.credits import CreditService, Recorded, refusal_error
from eulen.accounts.entitlements import (
    DeepResearchAccess,
    deep_research_run_cap,
    effective_tier,
    entitlements_for,
    permits,
)
from eulen.accounts.ledger import (
    ComputePurpose,
    ModelCall,
    Purpose,
    Reservation,
    lock_account,
    reservation_for,
)
from eulen.accounts.metering import AbsorbedCause, Action
from eulen.accounts.models import Language, User
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import context as agent_context
from eulen.agent import research_tools, runs
from eulen.agent.checkpoint import RoundRecord, RunCheckpoint, UnsupportedCheckpointError
from eulen.agent.models import (
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
    TaskRun,
    TaskRunFailure,
)
from eulen.agent.research_tools import (
    ResearchBudget,
    SearchContext,
    build_search_tool,
    build_skill_tool,
)
from eulen.agent.runs import Outcome
from eulen.agent.stopcondition import (
    Evidence,
    RunTermStatistics,
    StopWeights,
    new_statistics,
    semantic_coverage,
    unit,
)
from eulen.agent.toolloop import StopRequestedError, ToolRunSet, run_tool_loop
from eulen.chat import service as chat_service
from eulen.chat.models import MessageCitation, Thread
from eulen.chat.streaming import (
    GenerationStream,
    NotificationStream,
    ThreadActivity,
    done,
    error,
    research_progress,
    stopped,
)
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController
from eulen.inference.client import InferenceClient, InferenceError, InferenceRequest, answer_of
from eulen.inference.metered import (
    HoldExhaustedError,
    predicted_cost,
    request_prediction,
)
from eulen.inference.metered import (
    Turn as MeteredTurn,
)
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message as WireMessage
from eulen.inference.wire import WireRole
from eulen.knowledge import citations as citation_rules
from eulen.knowledge import corpus, passages
from eulen.knowledge.passages import Passage
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.text import query_language
from eulen.services import skills as skill_library
from eulen.services.models import Notification, NotificationCategory
from eulen.services.notifications import Notifier
from eulen.services.skills import Skill

logger = logging.getLogger(__name__)

MAX_CITATION_ATTEMPTS: Final = 2
"""Mirrors §10.12's own constant for a chat turn: the report, and one corrective
regeneration, before the terminal uncited degradation."""


class DeepResearchPlan(BaseModel):
    """§12.3's structured plan, stored on `deep_research_runs.plan` (§9.6)."""

    angles: list[str] = Field(default_factory=list)
    """A handful of distinct angles or sub-questions worth researching, in the
    student's own framing."""

    skills: list[str] = Field(default_factory=list)
    """The skills the report should follow, by identifier — the run's automatic choice, made on
    the call the plan already is (§15.6). Read against the library and merged under the student's
    own choice (`services.skills.combine`); an invented identifier is dropped."""


PLANNING_INSTRUCTION: Final = (
    "The student wants a deep, multi-source research pass on the question above. "
    "Before searching anything, break it down into a small number of distinct angles "
    "or sub-questions worth investigating separately — the kind of breakdown a "
    "thorough researcher would sketch before starting. Do not answer the question "
    "itself yet."
)

PLAN_SKILL_LEAD: Final = "Also list in `skills` the skills the report should follow."
"""Where the run's skill choice joins the plan (§15.6): the lead-in to `services.skills.MENU`
and its selection rule, appended to `PLANNING_INSTRUCTION` in the same message."""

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


BRIEF_TEMPLATE: Final = (
    "[your research notes]\n"
    "These are your own notes on this search, for planning the answer: cover each angle, and say "
    "where the evidence stayed thin. They are not sources. State a fact only from the passages "
    "below, and cite only those.\n"
    "Angles to cover:\n{angles}\n"
    "{noted}[end of research notes]"
)
"""What the report's writer is told about the research besides its passages (§12.3).

The passages alone say what was found and nothing of what was looked for. The plan's angles and
each round's closing note, which says what is still thin, existed only in the rounds' transcript,
and the report is written without it: an angle that found nothing was therefore left out in
silence, where `SYNTHESIS_INSTRUCTION` asks for it to be said. The transcript itself is not sent.
It is every search and every result, and what matters in it is these few lines."""

BRIEF_TOKENS: Final = 2_000
"""The most the notes may cost the report's prompt, held for in `synthesis_reserve`. Held to by
keeping the angles and then the latest notes, because a later round's note is written knowing what
the earlier ones found."""

NOTE_CHARACTERS: Final = 1_000
"""The most of one angle or one round's note that is kept. Both are asked for as a sentence or
two; a model that wrote more must not spend the whole bound on one of them."""


def research_brief(plan: DeepResearchPlan, transcript: Sequence[WireMessage]) -> str | None:
    """The run's notes for its own report, or `None` where the run planned nothing and noted
    nothing. A round's note is the answer that ended it: the only assistant message in the
    transcript that calls no tool."""

    def line(text: str) -> str:
        return " ".join(text.split())[:NOTE_CHARACTERS]

    angles = [f"- {line(angle)}" for angle in plan.angles if angle.strip()]
    notes = [
        f"- Round {number}: {line(message.content)}"
        for number, message in enumerate(
            (m for m in transcript if m.role is WireRole.ASSISTANT and not m.tool_calls), start=1
        )
        if message.content.strip()
    ]
    if not angles and not notes:
        return None

    def written() -> str:
        noted = "What each round noted:\n" + "\n".join(notes) + "\n" if notes else ""
        return BRIEF_TEMPLATE.format(
            angles="\n".join(angles) or "- the question itself", noted=noted
        )

    while (angles or notes) and count_text(written()) > BRIEF_TOKENS:
        if notes:
            notes.pop(0)
        else:
            angles.pop()
    return written() if angles or notes else None


def _stop_weights(settings: AppSettings, *, arabic: bool) -> StopWeights:
    """§12.3's weights and one language's calibration of them."""
    return StopWeights(
        coverage=settings.deep_research_stop_weight_coverage,
        consistency=settings.deep_research_stop_weight_consistency,
        saturation=settings.deep_research_stop_weight_saturation,
        threshold=(
            settings.deep_research_stop_threshold_ar
            if arabic
            else settings.deep_research_stop_threshold
        ),
        min_sources=(
            settings.deep_research_stop_min_sources_ar
            if arabic
            else settings.deep_research_stop_min_sources
        ),
        min_batches=settings.deep_research_stop_min_batches,
        # These thresholds belong to the semantic calibration even if its measurement
        # is disabled. They must never be applied to lexical coverage instead.
        semantic=True,
    )


async def _plus_runs_in_window(
    session: AsyncSession, user_id: uuid.UUID, *, since: datetime
) -> int:
    """How many Deep Research runs this student has started in the trailing window
    (§12.4), counting the ones that consumed the allowance.

    **A run that failed on Eulen's or the provider's side does not count** (founder,
    2026-10-13). The allowance is for the capability the student actually drew on; a run they
    never received a report from because Eulen could not deliver one — a provider failure, an
    internal error, a hold closed under it, a checkpoint it could not resume from — must not burn
    their single Plus slot, and excluding it here *is* the refund, atomically: the run's terminal
    `failed` state and this count are the same row read at different times, so there is no
    separate credit to return and no window in which the two disagree. A run the student
    **cancelled** counts, because that is the student's own choice to have drawn on it (§12.3
    settles a cancelled run against the work it performed).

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
    dial: str,
    levels: ReasoningLevels,
    context: Sequence[WireMessage] = (),
    *,
    skill_choice: bool = True,
) -> InferenceRequest:
    """The plan call, with the thread's conversation ahead of the query where the run carries
    one (§12.2). No region B and no memory — see `eulen/agent/context.py`.

    The skill choice rides it unless `skill_choice` is false: a run whose student chose a skill
    in every category has nothing left to pick (§15.6). A hold is sized with it, which is the
    most the call can carry."""
    asked = [PLANNING_INSTRUCTION]
    if skill_choice:
        asked.extend((PLAN_SKILL_LEAD, skill_library.MENU, skill_library.selection_clause()))
    return InferenceRequest(
        messages=(
            region_a(language),
            *context,
            WireMessage.user(query),
            WireMessage.user("\n\n".join(asked)),
        ),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=effort_for(Purpose.DEEP_RESEARCH_PLAN, dial, levels),
    )


def synthesis_reserve(
    metering: CreditService,
    client: InferenceClient,
    dial: str,
    at: datetime,
) -> Decimal:
    """What a run keeps aside for its report from the first step (§12.3).

    The prediction of a report (§32.108): what syntheses have measurably read and written. Its
    prompt does not exist yet, so its size is the measured one, and only where nothing was
    measured the context budget — a ceiling a real synthesis never approaches, since it reads
    at most `deep_research_search_result_budget` passages. Refunded when the run settles.

    A measured report carries the most skill text a report can (`services.skills.
    WORST_CASE_TOKENS`) and the longest research notes (`BRIEF_TOKENS`) on top: both are decided
    as the run goes (§12.3, §15.6), and the reports that were measured carried neither.
    """
    effort = effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, dial, client.levels)
    measured = metering.predicted_input(Purpose.DEEP_RESEARCH_SYNTHESIS.value, effort, at)
    return predicted_cost(
        metering,
        client,
        input_tokens=(
            measured + skill_library.WORST_CASE_TOKENS + BRIEF_TOKENS
            if measured is not None
            else metering.settings.context_budget_tokens
        ),
        purpose=Purpose.DEEP_RESEARCH_SYNTHESIS,
        effort=effort,
        at=at,
    )


def opening_hold(
    metering: CreditService,
    client: InferenceClient,
    *,
    language: Language,
    query: str,
    dial: str,
    at: datetime,
    context: Sequence[WireMessage] = (),
) -> Decimal:
    """What a run holds to start: its plan, its first research round, and its report.

    The first round reads what the plan read plus one instruction, so it is bounded by the
    plan's own prompt. Held at start so an admitted run always researches at least once and
    always reports; every round after it is held as it comes (`Turn.enable_steps`). The
    thread's conversation, where one travels with the run, is part of what the plan reads and
    so part of what the hold must cover.
    """
    plan = request_prediction(
        metering, client, _planning_request(language, query, dial, client.levels, context), at
    )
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
    origin: dict[str, str] | None = None,
    skills: Sequence[Skill] = (),
    idempotency_key: str | None = None,
) -> DeepResearchRun:
    """§12.2's one entry point for both doors: refuse, hold, then open the run.

    Refuses in this order, each a distinct honest reason (§26.3): unconfirmed, then
    not entitled, then Plus's own rolling allowance, then the general pool's own
    admission. Nothing expensive happens before the last of these — the hold is the
    first thing that can cost anything.

    The reasoning dial and language the hold was sized for are recorded on the run's
    checkpoint, so the run executes at the setting its hold covers whatever the student
    changes while it waits. `origin` names the scheduled-task occurrence that launched the run,
    if one did, so the run can report back to it when it ends. `skills` are the student's own
    choice, already checked (§15.6): they shape the report the run writes and nothing the run
    searches for, and the plan and the research may add to them, never replace them.

    **A retried request with the same `idempotency_key` is the same run** (§26.3): a
    double-click, or a client that resends after a dropped response, finds the run it already
    started and is handed it back — no second reservation, no second run. The key is looked up
    before the entitlement and allowance checks and before any hold, so the retry is cheap; the
    unique `(user_id, idempotency_key)` constraint is what makes two genuinely concurrent
    requests resolve to one run rather than two.
    """
    if not confirmed:
        raise errors.confirmation_required()

    if idempotency_key is not None:
        # The student's own row, locked before the key is looked up, so two retries that arrive
        # at once serialise: the second waits for the first's run to commit and finds it, rather
        # than both missing it and racing the unique constraint to a `500`. The same lock the
        # Plus allowance takes below; re-taking it in one transaction is free.
        await lock_account(session, user.id)
        existing = await session.scalar(
            select(DeepResearchRun).where(
                DeepResearchRun.user_id == user.id,
                DeepResearchRun.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return existing

    moment = now if now is not None else datetime.now(UTC)
    entitlements = entitlements_for(subscription)
    if not permits(entitlements, Action.DEEP_RESEARCH):
        raise errors.not_entitled()

    if entitlements.deep_research is DeepResearchAccess.LIMITED:
        # Serialise this student's Plus admissions for the rest of the transaction, so the
        # count and the insert it permits are one decision: two concurrent starts would
        # otherwise both read room for the single run and both take it. This is the caller's
        # own transaction, and the row it locks is the student's — the admission itself
        # serialises separately, on `lock_admission` (`eulen.data.locks`), because it cannot
        # hold the row a caller's transaction is already waiting to commit.
        await lock_account(session, user.id)
        window_start = moment - timedelta(days=5)
        if await _plus_runs_in_window(
            session, user.id, since=window_start
        ) >= deep_research_run_cap(settings, effective_tier(subscription)):
            raise errors.deep_research_allowance_exhausted()

    # The thread's own recent messages, region C and nothing else — part of what the plan reads
    # and therefore part of the hold (§12.2, `eulen/agent/context.py`). Read once, here, and kept
    # on the checkpoint, so what the run sends is what was held for. The caller has already
    # proved the student may post in this thread.
    context = await agent_context.conversation(
        session, thread_id, limit=settings.agent_context_max_messages
    )
    admission = await credit_service.reserve(
        subscription,
        action=Action.DEEP_RESEARCH,
        now=moment,
        hold=opening_hold(
            credit_service,
            client,
            language=user.preferred_language,
            query=query,
            dial=client.levels.resolve(user.reasoning_default),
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
        idempotency_key=idempotency_key,
        reservation_id=admission.reservation.id,
        credits_reserved=admission.reservation.credits,
        checkpoint=RunCheckpoint(
            dial=client.levels.resolve(user.reasoning_default),
            language=user.preferred_language.value,
            context=list(context),
            origin=origin,
            skills=skill_library.identifiers(skills),
        ).to_json(),
    )
    session.add(run)
    await session.flush()
    return run


def skills_of(run: DeepResearchRun) -> tuple[str, ...]:
    """The skills a run follows so far, by identifier, as its checkpoint records them (§15.6) —
    read without parsing the rest of the checkpoint, which a status read has no use for."""
    stored = (run.checkpoint or {}).get("skills", [])
    return tuple(str(item) for item in stored) if isinstance(stored, list) else ()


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
        activity: ThreadActivity,
        settings: AppSettings,
        notifier: Notifier | None = None,
        embed: research_tools.EmbedFn | None = None,
    ) -> None:
        self.database = database
        self.client = client
        self.structured = structured
        self.admission = admission
        self.credits = credit_service
        self.knowledge = knowledge
        self.stream = stream
        self.notifications = notifications
        self.activity = activity
        self.settings = settings
        self.notifier = notifier
        self.embed = embed


async def request_cancel(
    metering: CreditService,
    session: AsyncSession,
    run: DeepResearchRun,
    subscription: Subscription,
    *,
    now: datetime | None = None,
) -> bool:
    """A student's Cancel (§12.3). The caller holds the run's row lock.

    Records the request, and — when no executor is alive to see it — closes the run itself:
    its hold is settled against the work it performed (nothing, for a run that never
    started) and nothing is delivered. Returns whether the run was closed here; `False`
    means a live executor will close it at its next step, or that the run had already ended.
    """
    moment = now if now is not None else datetime.now(UTC)
    if run.status not in (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING):
        return False
    if run.cancel_requested_at is None:
        run.cancel_requested_at = moment
    if runs.lease_is_live(run, moment):
        return False
    await _close_cancelled(metering, session, run, subscription, at=moment)
    return True


async def _close_cancelled(
    metering: CreditService,
    session: AsyncSession,
    run: DeepResearchRun,
    subscription: Subscription,
    *,
    at: datetime,
    reservation: Reservation | None = None,
    recorded: Sequence[Recorded] = (),
) -> None:
    """Finish a run as cancelled, settling what it did. The caller holds the row lock.

    Settled rather than released: a run that performed work is charged for exactly that
    (§12.3), and one that performed none is charged nothing and gets its whole hold back.
    """
    run.status = DeepResearchStatus.CANCELLED
    run.stop_reason = DeepResearchStopReason.CANCELLED
    run.finished_at = at
    runs.surrender(run)
    await runs.settle_or_release(
        metering, session, run, subscription, at=at, reservation=reservation, recorded=recorded
    )


@dataclass(slots=True)
class _Claimed:
    """Everything an executor needs, read once under the claim's row lock."""

    run_id: uuid.UUID
    token: uuid.UUID
    user_id: uuid.UUID
    thread_id: uuid.UUID
    query: str
    plan: DeepResearchPlan | None
    language: Language
    university_id: uuid.UUID | None
    major_id: uuid.UUID | None
    dial: str
    shared: bool
    subscription: Subscription
    reservation: Reservation
    checkpoint: RunCheckpoint
    carried: Decimal


async def _claim(run_id: uuid.UUID, collaborators: RunCollaborators) -> _Claimed | Outcome:
    """Take the lease on a run, or say why there is nothing for this executor to do.

    Under the row lock, in one transaction: a finished run is left alone (§24.3's at-least-once
    delivery); a run another executor is working is left to it; a run whose hold was closed by
    someone else is failed rather than run unpaid; a run whose student cancelled while nobody
    was executing it is closed as cancelled; and anything else is given to this executor, with
    the state it needs read back — the hold from the ledger (only the ledger records whether
    purchased credits paid for it, and a refund has to return them there), what the run has
    already spent, and its checkpoint.
    """
    settings = collaborators.settings
    now = datetime.now(UTC)
    ended: tuple[str, uuid.UUID, uuid.UUID, Notification | None] | None = None
    async with collaborators.database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None or run.status not in (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING):
            return Outcome("terminal")
        if runs.lease_is_live(run, now):
            assert run.lease_expires_at is not None
            return Outcome("leased", retry_after=(run.lease_expires_at - now).total_seconds() + 1)
        user = await session.get(User, run.user_id)
        if user is None or run.reservation_id is None:  # pragma: no cover — invariant
            return Outcome("terminal")
        subscription = await resolve_subscription(session, run.user_id)
        reservation = await reservation_for(session, run.reservation_id)
        checkpoint: RunCheckpoint | None
        try:
            checkpoint = RunCheckpoint.from_json(run.checkpoint)
        except UnsupportedCheckpointError:
            checkpoint = None
        if checkpoint is None:
            # Written by a version of the code this worker is not: it cannot be resumed from, and
            # retrying would only meet it again. Fail the run and give the hold back rather than
            # leaving it to be dispatched, and to fail, for as long as the hold lasts.
            logger.error(
                "A run's checkpoint is of a version this worker cannot read; failing the run",
                extra={"deep_research_run_id": str(run.id)},
            )
            run.status = DeepResearchStatus.FAILED
            run.stop_reason = DeepResearchStopReason.FAILED
            run.finished_at = now
            runs.surrender(run)
            if reservation is not None:
                await collaborators.credits.release(
                    session, subscription, reservation=reservation, at=now
                )
            ended = ("failed", run.thread_id, run.user_id, None)
        elif reservation is None:
            # Closed already — settled or released by whoever closed it — so there is
            # nothing left to charge this run against, and running it would be unpaid work.
            run.status = DeepResearchStatus.FAILED
            run.stop_reason = DeepResearchStopReason.FAILED
            run.finished_at = now
            runs.surrender(run)
            report = await _report_origin(session, checkpoint.origin, "failed", None)
            notice = None
            if report is not None and collaborators.notifier is not None:
                notice = await collaborators.notifier.record_for(
                    session,
                    run.user_id,
                    category=NotificationCategory.AGENT_TASK_RESULT,
                    payload=report,
                )
            ended = ("failed", run.thread_id, run.user_id, notice)
        elif run.cancel_requested_at is not None:
            await _close_cancelled(
                collaborators.credits, session, run, subscription, at=now, reservation=reservation
            )
            ended = ("cancelled", run.thread_id, run.user_id, None)
        else:
            token = runs.grant(run, now, settings.agent_run_lease_seconds)
            run.status = DeepResearchStatus.RUNNING
            run.started_at = run.started_at or now
            if checkpoint.dial is None:
                checkpoint.dial = collaborators.client.levels.resolve(user.reasoning_default)
                checkpoint.language = user.preferred_language.value
                run.checkpoint = checkpoint.to_json()
            thread = await session.get(Thread, run.thread_id)
            return _Claimed(
                run_id=run.id,
                token=token,
                user_id=run.user_id,
                thread_id=run.thread_id,
                query=run.query,
                plan=DeepResearchPlan.model_validate(run.plan) if run.plan is not None else None,
                language=Language(checkpoint.language or user.preferred_language.value),
                university_id=user.university_id,
                major_id=user.major_id,
                dial=collaborators.client.levels.resolve(checkpoint.dial),
                # Read as the run starts rather than when it was requested: a report lands
                # where the thread is *now*, so a thread shared since the request is a
                # group's report (§16.5).
                shared=thread is not None and thread.shared_thread_id is not None,
                subscription=subscription,
                reservation=reservation,
                checkpoint=checkpoint,
                carried=await collaborators.credits.student_spend(session, reservation.id),
            )

    assert ended is not None
    status, thread_id, user_id, notice = ended
    await announce(
        collaborators,
        run_id,
        thread_id,
        user_id,
        status,
        batches=0,
        confidence=0.0,
        message_id=None,
    )
    await _notify_origin(collaborators, notice)
    return Outcome(status)


RESEARCH_FAILED_REASON: Final = "The research run could not be completed."


async def _report_origin(
    session: AsyncSession,
    origin: dict[str, str] | None,
    status: str,
    message_id: uuid.UUID | None,
) -> dict[str, Any] | None:
    """Tell the scheduled-task occurrence that launched a run how it ended, in the run's own
    ending transaction, and return the payload to record durably in that same transaction.

    A completed run gives its occurrence its result; a failed one gives it the reason, so the
    occurrence's history never reads as a launch that went nowhere. A run the student cancelled
    reports nothing: the student's own Cancel is not news to the student.

    The typed facts move with the prose (`task_runs.result_message_id`, `failure_code`): the
    report's message replaces the run's id in `result_ref`, as it always has, while
    `research_run_id` — written when the occurrence launched this run — is left as it is, so
    the occurrence still names the run it launched after the run has ended.
    """
    if not origin or status not in ("completed", "failed"):
        return None
    task_run = await session.get(TaskRun, uuid.UUID(origin["task_run_id"]))
    degraded = status == "failed"
    if task_run is not None:
        if degraded:
            task_run.failure_reason = RESEARCH_FAILED_REASON
            task_run.failure_code = TaskRunFailure.RESEARCH_FAILED
        else:
            task_run.surfaced = True
            task_run.result_ref = str(message_id)
            task_run.result_message_id = message_id
    return {
        "task_id": origin["task_id"],
        "task": origin["label"],
        "result_ref": str(message_id) if message_id is not None else None,
        "degraded": degraded,
    }


async def _notify_origin(collaborators: RunCollaborators, notice: Notification | None) -> None:
    """Deliver channels after commit; the scheduled student's notification is already durable."""
    if notice is None or collaborators.notifier is None:
        return
    try:
        await collaborators.notifier.deliver(notice, at=datetime.now(UTC))
    except Exception:
        logger.warning(
            "A task's research result could not be notified; its row says it",
            exc_info=True,
            extra={"scheduled_task_id": notice.payload.get("task_id")},
        )


class Channels(Protocol):
    """The three streams a run's ending is announced on — carried by a worker's
    `RunCollaborators` and by the API process's `AgentRuntime` alike, because a Cancel the
    route itself carried out is announced from the route."""

    @property
    def stream(self) -> GenerationStream: ...

    @property
    def notifications(self) -> NotificationStream: ...

    @property
    def activity(self) -> ThreadActivity: ...


async def announce(
    collaborators: Channels,
    run_id: uuid.UUID,
    thread_id: uuid.UUID,
    user_id: uuid.UUID,
    status: str,
    *,
    batches: int,
    confidence: float,
    message_id: uuid.UUID | None,
) -> None:
    """Tell everyone watching how a run ended — on the run's own stream (for the student who
    started it) and on its thread's activity stream (for everyone who shares the thread).

    After the commit that decided it, and never able to fail the run: a stream is a courtesy
    on top of rows that already say the same thing.
    """
    progress = research_progress(
        batches_completed=batches,
        confidence=confidence,
        run_id=str(run_id),
        status=status,
        message_id=str(message_id) if message_id is not None else None,
    )
    if status == "completed" and message_id is not None:
        terminal = done(message_id=str(message_id))
    elif status == "cancelled":
        terminal = stopped(message_id="", by=str(user_id))
    else:
        terminal = error(errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
    try:
        await collaborators.stream.publish(str(run_id), progress)
        await collaborators.stream.publish(str(run_id), terminal)
        await collaborators.activity.publish(str(thread_id), progress)
        await collaborators.notifications.publish(str(user_id), done(message_id=str(run_id)))
    except Exception:
        logger.warning(
            "A run's ending could not be announced; its row says it",
            exc_info=True,
            extra={"deep_research_run_id": str(run_id)},
        )


@dataclass(frozen=True, slots=True)
class _Report:
    text: str
    citations: tuple[citation_rules.Citation, ...]


class _Execution:
    """One executor's work on one claimed run: research, then the report, then the ending."""

    def __init__(self, collaborators: RunCollaborators, claimed: _Claimed) -> None:
        self.c = collaborators
        self.claimed = claimed
        self.settings = collaborators.settings
        self.checkpoint = claimed.checkpoint
        if not claimed.shared:
            # This executor searches with the thread private, so it may read the student's own
            # uploads; the run's report must not later land in front of a group (`_complete`).
            self.checkpoint.read_private = True
        self.dial = claimed.dial
        self.prefix: tuple[WireMessage, ...] = (
            region_a(claimed.language),
            *claimed.checkpoint.context,
            WireMessage.user(claimed.query),
        )
        self.plan = claimed.plan or DeepResearchPlan(angles=[claimed.query])
        self.research_language = query_language(claimed.query, fallback=claimed.language.value)
        self.weights = _stop_weights(self.settings, arabic=self.research_language == "ar")

        self.turn = MeteredTurn(
            client=collaborators.client,
            structured=collaborators.structured,
            admission=collaborators.admission,
            metering=collaborators.credits,
            database=collaborators.database,
            subscription=claimed.subscription,
            reservation=claimed.reservation,
        )
        self.turn.enable_steps(
            protected=synthesis_reserve(
                collaborators.credits, collaborators.client, self.dial, datetime.now(UTC)
            )
        )
        self.turn.enable_write_ahead(carried=claimed.carried)

        self.budget = ResearchBudget(
            queries_remaining=self.settings.deep_research_query_budget,
            results_remaining=self.settings.deep_research_search_result_budget,
            calls_remaining=self.settings.deep_research_tool_call_ceiling,
            round_characters=self.settings.deep_research_output_character_budget,
        )
        self.seen = self.checkpoint.restore(self.budget)

        # The statistic is rebuilt from the evidence of the rounds already finished, in order.
        # That needs the embedder when this calibration's coverage term is the semantic one, so it
        # happens in `_load_statistics` at the top of the run rather than here (§32.47).
        self.query_text = claimed.query
        self.query_vector: tuple[float, ...] | None = None
        self.source_sums: dict[str, list[float]] = {}
        self._embedding_lock = asyncio.Lock()
        self.semantic_ok = self.settings.deep_research_stop_semantic and self.c.embed is not None

        context = SearchContext(
            user_id=claimed.user_id,
            shared=claimed.shared,
            language=claimed.language.value,
            university_id=claimed.university_id,
            major_id=claimed.major_id,
            rung_ceiling=collaborators.knowledge.rung_ceiling,
            descent_seconds=collaborators.knowledge.descent_seconds,
            embed=self._meter_embedding if collaborators.embed is not None else None,
            reservation_id=claimed.reservation.id,
            record=None,  # `_meter_embedding` writes the receipt before returning.
        )
        self.tools = ToolRunSet(
            (
                build_search_tool(collaborators.knowledge, context=context, budget=self.budget),
                build_skill_tool(self.checkpoint),
            )
        )
        self.guard = runs.RunGuard(
            collaborators.database,
            DeepResearchRun,
            claimed.run_id,
            claimed.token,
            running=DeepResearchStatus.RUNNING,
            lease_seconds=self.settings.agent_run_lease_seconds,
            heartbeat_seconds=self.settings.agent_run_heartbeat_seconds,
        )

    # ------------------------------------------------------------------------ running ---

    async def run(self, *, final_attempt: bool) -> Outcome:
        try:
            async with self.guard:
                # No action may outlive its hold (`admitted_work_ceiling`): one still
                # working when `release_stranded` reached it would have its credits
                # returned under it. Running out is a provider failure like any other.
                deadline = asyncio.timeout(
                    self.c.credits.seconds_left(self.claimed.reservation, datetime.now(UTC))
                )
                try:
                    async with deadline:
                        await self._research()
                        report = await self._report()
                except TimeoutError:
                    if not deadline.expired():
                        raise
                    logger.warning(
                        "Deep Research ran out of its hold's lifetime",
                        extra={"deep_research_run_id": str(self.claimed.run_id)},
                    )
                    return await self._fail()
                return await self._complete(report)
        except runs.LeaseLostError:
            return Outcome("lost")
        except StopRequestedError:
            if self.guard.lost:
                return Outcome("lost")
            return await self._cancel()
        except asyncio.CancelledError:
            # The worker is shutting down or the job was cancelled: the run is not over. Give
            # the lease back so the redelivered job takes it at once, and let the next
            # executor continue from the last checkpoint.
            await asyncio.shield(self._yield_lease())
            raise
        except Exception:
            logger.exception(
                "Deep Research run failed",
                extra={"deep_research_run_id": str(self.claimed.run_id)},
            )
            if not final_attempt:
                await self._yield_lease()
                raise
            await self._fail()
            raise

    # ----------------------------------------------------------------------- research ---

    async def _save(self, **fields: object) -> None:
        """Write the checkpoint and the given columns, fenced by the lease.

        The calls made since the last write go to the ledger first, so a round that is
        checkpointed has every call it made on the ledger -- a search's query embedding is made
        between provider calls and would otherwise wait for the next one to be written.
        """
        await self.turn.persist()
        async with self.c.database.session() as session:
            run = await self._lock(session)
            run.checkpoint = self.checkpoint.to_json()
            for name, value in fields.items():
                setattr(run, name, value)

    async def _plan_run(self) -> None:
        await self.guard.check()
        request = _planning_request(
            self.claimed.language,
            self.claimed.query,
            self.dial,
            self.c.client.levels,
            self.checkpoint.context,
            skill_choice=skill_library.selectable(skill_library.recall(self.checkpoint.skills)),
        )
        try:
            planned = await self.turn.parse(request, DeepResearchPlan)
            if planned.value.angles:
                self.plan = planned.value
            # The plan's skill choice, under the student's own (§15.6).
            self.checkpoint.skills = skill_library.identifiers(
                skill_library.combine(
                    skill_library.recall(self.checkpoint.skills),
                    skill_library.automatic(planned.value.skills),
                )
            )
        except InferenceError:
            logger.warning(
                "Deep Research planning call failed; continuing unplanned", exc_info=True
            )
        self.checkpoint.planned = True
        # The column is what the run researches; the skills it chose are the checkpoint's, read
        # against the library above — the plan's own list may name identifiers Eulen lacks.
        await self._save(plan=self.plan.model_dump(mode="json", exclude={"skills"}))

    # ------------------------------------------------------------------- statistics ---

    async def _load_statistics(self) -> RunTermStatistics:
        """Rebuild the statistic from the checkpoint, measuring coverage semantically if this
        language's calibration uses it (§32.47).

        Finished rounds use cached vectors and their recorded coverage, without provider calls.
        An old checkpoint without these measurements retains the research ceiling fallback.
        Anything that goes wrong leaves `semantic_ok` false rather than substituting a signal
        whose threshold was never calibrated.
        """
        statistics = new_statistics(self.query_text, language=self.research_language)
        by_id = {passage.chunk_id: passage for passage in self.checkpoint.passages}
        if self.semantic_ok:
            await self._embed_query()
        for record in self.checkpoint.rounds:
            evidence = research_tools.evidence_of(
                tuple(by_id[chunk_id] for chunk_id in record.passage_ids if chunk_id in by_id)
            )
            await self._cover(evidence, replaying=True)
            statistics.observe_batch(evidence, searched=record.searched, coverage=record.coverage)
        return statistics

    async def _embed_query(self) -> None:
        """The question's vector, or nothing — a failure leaves the run without a semantic term."""
        vector = await self._stop_embedding(
            self.query_text, cached_only=bool(self.checkpoint.rounds)
        )
        if vector is None:
            self.semantic_ok = False
            return
        self.query_vector = tuple(vector)

    async def _stop_embedding(
        self, text: str, *, cached_only: bool = False
    ) -> tuple[float, ...] | None:
        """Check cancellation and durably meter a stopping measurement, including failures."""
        await self.guard.check()
        key = hashlib.sha256(f"{self.settings.embedding_model}\0{text}".encode()).hexdigest()
        cached = self.checkpoint.stop_embeddings.get(key)
        if cached is not None:
            try:
                vector = unit(cached)
            except ValueError:
                return None
            if self.query_vector is None or len(vector) == len(self.query_vector):
                return vector
            return None
        if cached_only:
            return None
        try:
            answered = await self._meter_embedding(text)
        except HoldExhaustedError:
            # The student's hold cannot pay for the measurement: that ends the research
            # (§12.3, §18.5), and the callers stop on it. It is not a provider outage.
            raise
        except InferenceError:
            logger.warning("Stopping embedding unavailable; retaining remaining research rounds")
            return None
        if not answered.vectors or len(answered.vectors) != 1:
            return None
        try:
            vector = unit(answered.vectors[0])
        except ValueError:
            logger.warning("Invalid stopping embedding; retaining remaining research rounds")
            return None
        if self.query_vector is not None and len(vector) != len(self.query_vector):
            logger.warning("Stopping embedding dimension changed; retaining research rounds")
            return None
        self.checkpoint.stop_embeddings[key] = list(vector)
        async with self.c.database.session() as session:
            run = await self._lock(session)
            # Do not checkpoint a partly finished round's transcript or budget here.
            # Only the vector cache advances; the round still commits through `_save`.
            stored = dict(run.checkpoint or self.claimed.checkpoint.to_json())
            stored["stop_embeddings"] = dict(self.checkpoint.stop_embeddings)
            run.checkpoint = stored
        return vector

    async def _meter_embedding(self, text: str) -> corpus.Embedded:
        """Hold, cancel-check and persist every retrieval or stopping embedding receipt."""
        # Search queries can arrive concurrently. Their bounds must not all spend the
        # same available hold before any receipt is written.
        async with self._embedding_lock:
            return await self._meter_embedding_serial(text)

    async def _meter_embedding_serial(self, text: str) -> corpus.Embedded:
        await self.guard.check()
        assert self.c.embed is not None
        model = self.settings.embedding_model
        if model is None:
            raise ValueError("A research embedder requires its configured model for the hold.")
        await self.turn.hold_call(
            ModelCall(
                purpose=ComputePurpose.EMBEDDING,
                model_requested=model,
                occurred_at=datetime.now(UTC),
                # A byte-level tokenizer cannot consume more tokens than UTF-8 bytes.
                # This is a hold bound only; billing uses the provider's receipt below.
                input_tokens=len(text.encode("utf-8")),
                estimated=True,
            )
        )
        await self.guard.check()
        answered = await self.c.embed(text)
        for call in answered.calls:
            self.turn.record_call(call)
        await self.turn.persist()
        await self.guard.check()
        return answered

    async def _cover(
        self, evidence: Sequence[Evidence], *, replaying: bool = False
    ) -> float | None:
        """The semantic coverage after `evidence`, or None when it cannot be measured.

        Every passage is embedded once and summed into its source, so a document that arrived in
        two passages is one source here as it is everywhere else. A failure turns the semantic
        term off for the rest of the run rather than freezing the last number it produced — a
        stale coverage is a coverage that no longer describes what the run has read.
        """
        if not self.semantic_ok or self.query_vector is None or self.c.embed is None:
            return None
        for item in evidence:
            vector = await self._stop_embedding(item.text, cached_only=replaying)
            if vector is None:
                self.semantic_ok = False
                return None
            running = self.source_sums.get(item.source)
            if running is None:
                self.source_sums[item.source] = list(vector)
            else:
                for index, value in enumerate(vector):
                    running[index] += value
        if not self.source_sums:
            return None
        try:
            return semantic_coverage(
                self.query_vector, tuple(self.source_sums.values()), self.weights.min_sources
            )
        except ValueError:
            self.semantic_ok = False
            logger.warning("Invalid pooled stopping vector; retaining remaining research rounds")
            return None

    async def _research(self) -> None:
        checkpoint = self.checkpoint
        ceiling = self.settings.deep_research_batch_ceiling
        if checkpoint.stop is not None:
            return
        if not checkpoint.planned:
            await self._plan_run()
        try:
            stats = await self._load_statistics()
        except HoldExhaustedError:
            checkpoint.stop = DeepResearchStopReason.CREDIT_CEILING.value
            await self._save()
            return

        angles = ", ".join(self.plan.angles) if self.plan.angles else self.claimed.query
        while checkpoint.rounds_done < ceiling and checkpoint.stop is None:
            await self.guard.check()
            number = checkpoint.rounds_done + 1
            self.budget.begin_round(number, ceiling - number + 1)
            instruction = WireMessage.user(BATCH_INSTRUCTION_TEMPLATE.format(angles=angles))
            try:
                result = await run_tool_loop(
                    self.turn,
                    messages=(*self.prefix, *checkpoint.transcript, instruction),
                    purpose=Purpose.DEEP_RESEARCH_ROUND,
                    effort=effort_for(Purpose.DEEP_RESEARCH_ROUND, self.dial, self.c.client.levels),
                    tools=self.tools,
                    call_ceiling=self.budget.calls_remaining,
                    default_timeout_seconds=self.settings.tool_call_timeout_seconds,
                    seen=self.seen,
                    should_stop=self.guard.stopped,
                )
            except HoldExhaustedError:
                # The student's budget cannot hold another round: the research ends here and
                # the report is written from what was found (§12.3, §18.5).
                checkpoint.stop = DeepResearchStopReason.CREDIT_CEILING.value
                checkpoint.capture(self.budget, self.seen)
                await self._save()
                return

            checkpoint.transcript.extend(
                [instruction, *result.messages, WireMessage.assistant(result.final.message.content)]
            )
            self.budget.calls_remaining = max(
                0, self.budget.calls_remaining - result.tool_calls_made
            )
            shown = self.budget.round_evidence()
            searched = self.budget.searches_this_round > 0
            evidence = research_tools.evidence_of(shown)
            try:
                coverage = await self._cover(evidence)
            except HoldExhaustedError:
                coverage = None
                checkpoint.stop = DeepResearchStopReason.CREDIT_CEILING.value
            stats.observe_batch(evidence, searched=searched, coverage=coverage)
            checkpoint.rounds.append(
                RoundRecord(
                    number=number,
                    searched=searched,
                    passage_ids=tuple(passage.chunk_id for passage in shown),
                    coverage=coverage,
                )
            )
            checkpoint.capture(self.budget, self.seen)
            confidence = stats.confidence(self.weights)
            if checkpoint.stop is not None:
                pass
            elif stats.satisfied(self.weights):
                checkpoint.stop = DeepResearchStopReason.SATURATED.value
            elif self.budget.exhausted:
                checkpoint.stop = DeepResearchStopReason.SEARCH_CEILING.value
            elif number >= ceiling:
                checkpoint.stop = DeepResearchStopReason.BATCH_CEILING.value

            await self._save(
                batches_completed=number, confidence=Decimal(str(round(confidence, 5)))
            )
            await self._progress(number, confidence)

    async def _progress(self, batches: int, confidence: float) -> None:
        event = research_progress(
            batches_completed=batches,
            confidence=confidence,
            run_id=str(self.claimed.run_id),
            status="running",
        )
        try:
            await self.c.stream.publish(str(self.claimed.run_id), event)
            await self.c.activity.publish(str(self.claimed.thread_id), event)
        except Exception:
            logger.warning("A run's progress could not be published", exc_info=True)

    # ------------------------------------------------------------------ the report ---

    async def _report(self) -> _Report:
        """§12.3's final pass, §10.12's citation guarantee applied to the whole run's report.

        Each draft is checkpointed the moment it exists, so a run interrupted after the report
        was written — the most expensive call it makes — delivers that report on resumption
        rather than writing another.
        """
        checkpoint = self.checkpoint
        if checkpoint.stop is None:
            checkpoint.stop = DeepResearchStopReason.BATCH_CEILING.value
        self.turn.release_protection()
        gathered: tuple[Passage, ...] = tuple(self.budget.gathered.values())
        rendered = passages.block(list(gathered))
        body = rendered if rendered is not None else "No passages were retrieved."
        brief = research_brief(self.plan, checkpoint.transcript)
        if brief is not None:
            body = f"{brief}\n\n{body}"
        instruction = skill_library.fold(
            skill_library.recall(checkpoint.skills), SYNTHESIS_INSTRUCTION
        )
        base = (*self.prefix, WireMessage.user(f"{body}\n\n{instruction}"))
        effort = effort_for(Purpose.DEEP_RESEARCH_SYNTHESIS, self.dial, self.c.client.levels)

        if checkpoint.draft is None:
            await self.guard.check()
            request = InferenceRequest(
                messages=base, purpose=Purpose.DEEP_RESEARCH_SYNTHESIS, effort=effort
            )
            checkpoint.draft = answer_of(await self.turn.complete(request))
            checkpoint.draft_attempts = 1
            await self._save()

        async with self.c.database.session() as session:
            chunks = await corpus.chunk_texts(session, tuple(p.chunk_id for p in gathered))

        current = checkpoint.draft
        while True:
            verification = citation_rules.verify(current, list(gathered), chunks)
            citation_rules.log_outcome(verification, attempt=checkpoint.draft_attempts)
            checked = verification.citations
            if verification.passed:
                break
            if checkpoint.draft_attempts >= MAX_CITATION_ATTEMPTS:
                current = citation_rules.strip_all(current)
                checked = citation_rules.withdrawn(checked)
                break
            await self.guard.check()
            corrective = InferenceRequest(
                messages=(
                    *base,
                    WireMessage.assistant(current),
                    WireMessage.user(
                        citation_rules.corrective(verification.violations, list(gathered))
                    ),
                ),
                purpose=Purpose.DEEP_RESEARCH_SYNTHESIS,
                effort=effort,
            )
            try:
                # Eulen's own error to correct, so Eulen's cost (§18.9 Group B) — made only
                # while the student's absorbed budget can cover it.
                current = answer_of(
                    await self.turn.complete(
                        corrective, absorbed=AbsorbedCause.CITATION_REGENERATION
                    )
                )
            except InferenceError:
                current = citation_rules.strip_all(current)
                checked = citation_rules.withdrawn(checked)
                break
            checkpoint.draft = current
            checkpoint.draft_attempts += 1
            await self._save()
        return _Report(text=citation_rules.strip_bare(current, gathered), citations=checked)

    # ------------------------------------------------------------------------ endings ---

    async def _lock(self, session: AsyncSession) -> DeepResearchRun:
        """The run, row-locked — or `LeaseLostError` if it is no longer this executor's."""
        run = await session.get(DeepResearchRun, self.claimed.run_id, with_for_update=True)
        if (
            run is None
            or run.status is not DeepResearchStatus.RUNNING
            or not runs.holds(run, self.claimed.token)
        ):
            raise runs.LeaseLostError
        return run

    async def _complete(self, report: _Report) -> Outcome:
        """Deliver the report, complete the run and settle its hold: one transaction.

        The cancellation request is read under the same row lock the cancel route writes it
        under, so a run is completed or cancelled and never both, and a report is never
        delivered after a Cancel was honoured. Settlement is last, so the only failure that
        can separate it from the delivery is the commit itself — and then neither happened.
        """
        now = datetime.now(UTC)
        message_id: uuid.UUID | None = None
        notice: Notification | None = None
        async with self.c.database.session() as session:
            run = await self._lock(session)
            if run.cancel_requested_at is not None:
                await self._finish_cancelled(session, run, now)
            else:
                # Where the thread is *now* decides where a report lands (§16.5) — unless the run
                # searched while it was private and it has been shared since: those rounds may
                # have read the student's own uploads, which a shared thread never shows, so the
                # report goes to their own copy rather than in front of the group (§16.5.1).
                thread = await session.get(Thread, run.thread_id)
                private = (
                    self.checkpoint.read_private
                    and thread is not None
                    and thread.shared_thread_id is not None
                )
                message = await chat_service.deliver(
                    session,
                    run.thread_id,
                    author=run.user_id,
                    content=report.text,
                    title=run.query,
                    private=private,
                    skills=skill_library.identifiers(skill_library.recall(self.checkpoint.skills)),
                )
                # A span naming no retrieved passage has no chunk and so no row; it spends no
                # ordinal either, so the rows are numbered contiguously in the report's own
                # citation order — the order its markers appear in, which `created_at` cannot
                # give (every row here is written in one transaction).
                citable = [
                    citation for citation in report.citations if citation.chunk_id is not None
                ]
                for ordinal, citation in enumerate(citable):
                    session.add(
                        MessageCitation(
                            message_id=message.id,
                            chunk_id=citation.chunk_id,
                            quote=citation.quote,
                            char_start=citation.char_start,
                            char_end=citation.char_end,
                            page=citation.page,
                            verified=citation.verified,
                            ordinal=ordinal,
                        )
                    )
                run.status = DeepResearchStatus.COMPLETED
                run.stop_reason = DeepResearchStopReason(
                    self.checkpoint.stop or DeepResearchStopReason.BATCH_CEILING.value
                )
                run.message_id = message.id
                run.finished_at = now
                run.checkpoint = self.checkpoint.to_json()
                runs.surrender(run)
                await self.c.credits.settle(
                    session,
                    self.claimed.subscription,
                    reservation=self.turn.reservation,
                    calls=self.turn.recorded,
                    unresolved=self.turn.unresolved,
                    at=now,
                )
                message_id = message.id
                report_back = await _report_origin(
                    session, self.checkpoint.origin, "completed", message.id
                )
                if report_back is not None and self.c.notifier is not None:
                    notice = await self.c.notifier.record_for(
                        session,
                        self.claimed.user_id,
                        category=NotificationCategory.AGENT_TASK_RESULT,
                        payload=report_back,
                    )
            batches, confidence = run.batches_completed, float(run.confidence or 0)
        status = "completed" if message_id is not None else "cancelled"
        await self._announce(status, batches, confidence, message_id)
        await _notify_origin(self.c, notice)
        return Outcome(status)

    async def _finish_cancelled(
        self, session: AsyncSession, run: DeepResearchRun, now: datetime
    ) -> None:
        await _close_cancelled(
            self.c.credits,
            session,
            run,
            self.claimed.subscription,
            at=now,
            reservation=self.turn.reservation,
            recorded=self.turn.recorded,
        )

    async def _cancel(self) -> Outcome:
        """The student cancelled: charge for the work done, deliver nothing."""
        now = datetime.now(UTC)
        async with self.c.database.session() as session:
            run = await self._lock(session)
            await self._finish_cancelled(session, run, now)
            batches, confidence = run.batches_completed, float(run.confidence or 0)
        await self._announce("cancelled", batches, confidence, None)
        return Outcome("cancelled")

    async def _fail(self) -> Outcome:
        """The run failed on Eulen's or the provider's side: nothing is charged, and what it
        had cost is recorded as Eulen's (§20.5)."""
        now = datetime.now(UTC)
        notice: Notification | None = None
        try:
            async with self.c.database.session() as session:
                run = await self._lock(session)
                run.status = DeepResearchStatus.FAILED
                run.stop_reason = DeepResearchStopReason.FAILED
                run.finished_at = now
                run.checkpoint = self.checkpoint.to_json()
                runs.surrender(run)
                await self.c.credits.release(
                    session,
                    self.claimed.subscription,
                    reservation=self.turn.reservation,
                    calls=self.turn.recorded,
                    unresolved=self.turn.unresolved,
                    at=now,
                )
                report_back = await _report_origin(session, self.checkpoint.origin, "failed", None)
                if report_back is not None and self.c.notifier is not None:
                    notice = await self.c.notifier.record_for(
                        session,
                        self.claimed.user_id,
                        category=NotificationCategory.AGENT_TASK_RESULT,
                        payload=report_back,
                    )
                batches, confidence = run.batches_completed, float(run.confidence or 0)
        except runs.LeaseLostError:
            return Outcome("lost")
        await self._announce("failed", batches, confidence, None)
        await _notify_origin(self.c, notice)
        return Outcome("failed")

    async def _yield_lease(self) -> None:
        """Hand the run back, still `running`, for the next executor to continue."""
        try:
            async with self.c.database.session() as session:
                run = await session.get(DeepResearchRun, self.claimed.run_id, with_for_update=True)
                if run is not None and runs.holds(run, self.claimed.token):
                    runs.surrender(run)
        except Exception:
            logger.warning(
                "A run's lease could not be handed back; it lapses by itself",
                exc_info=True,
                extra={"deep_research_run_id": str(self.claimed.run_id)},
            )

    async def _announce(
        self, status: str, batches: int, confidence: float, message_id: uuid.UUID | None
    ) -> None:
        await announce(
            self.c,
            self.claimed.run_id,
            self.claimed.thread_id,
            self.claimed.user_id,
            status,
            batches=batches,
            confidence=confidence,
            message_id=message_id,
        )


async def execute(
    run_id: uuid.UUID, collaborators: RunCollaborators, *, final_attempt: bool = True
) -> Outcome:
    """The worker job body: claim the run, research, report, and end it exactly once.

    Idempotent against a redelivery (§24.3): a run that is terminal is left alone, one another
    executor holds is left to it, and one an earlier executor left part-way is continued from
    its checkpoint. `final_attempt` is whether the job will not be retried if this raises: on
    any attempt but the last a failure hands the lease back and re-raises, so the retry
    resumes; on the last it fails the run and refunds it.
    """
    claimed = await _claim(run_id, collaborators)
    if isinstance(claimed, Outcome):
        return claimed
    return await _Execution(collaborators, claimed).run(final_attempt=final_attempt)


__all__ = [
    "BATCH_INSTRUCTION_TEMPLATE",
    "BRIEF_TEMPLATE",
    "BRIEF_TOKENS",
    "PLANNING_INSTRUCTION",
    "SYNTHESIS_INSTRUCTION",
    "Channels",
    "DeepResearchPlan",
    "Outcome",
    "RunCollaborators",
    "announce",
    "execute",
    "opening_hold",
    "request_cancel",
    "research_brief",
    "skills_of",
    "start",
    "synthesis_reserve",
]
