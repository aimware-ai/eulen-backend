"""Council — independent takes, cross-review, first-person synthesis (§13).

## Model Experience

**Model-visible text:** the shared question, replayed unchanged for every stage; one
trailing role message per panelist at the take stage (`PANELIST_ROLES`); each other
panelist's take, at the review stage; and `SYNTHESIS_INSTRUCTION` at the last.

**Token effect:** the most token-hungry surface in the product (§13.3) —
`council_panelist_count` independent takes, the same number of cross-reviews, and one
synthesis pass, all at the student's own Council reasoning setting (§13.4). Charged exactly
what those calls cost at catalogued prices (§18.6), like every other action.

**KV cache effect:** this is §32.32's whole point. **Panelists differ by a trailing
role message, never by system prompt** — every take request replays the identical
`(region A, question)` prefix and appends one different final message, so N-1 of the N
takes read that shared prefix from the provider's cache instead of paying full price
for it N times over.

---

**Independent means independent: no panelist sees another's take until the review
stage** (§13.2). The take calls are issued concurrently precisely so none of them can
be biased by an answer that has not been computed yet — running them sequentially would
not violate this, but concurrency is what makes it true by construction rather than by
discipline at a call site.

**A panelist reviews the *others'*, never its own** (§13.2 step 3) — the review prompt
for panelist *i* lists every take except panelist *i*'s.

**The synthesis speaks as Eulen, not as a committee transcript** (§13.2 step 4,
§26.3's no-internal-disclosure rule extended here): nothing in `SYNTHESIS_INSTRUCTION`
names an "agent", a "panelist", or a model — the deliberation is visible to the student
as their own product feature, never as an implementation detail leaking into the
answer's voice.

**One hold for the whole session, at every call's hard bound** (§18.5, §18.6). A Council
half-run has no answer to give, so it is held whole before its first call — the takes at
their prompts' bounds, each review at the others' takes' output caps, the synthesis at every
take and review's — and charged exactly what it cost when it finishes. A session that
fails on Eulen's or the provider's side is released and its calls recorded as Eulen's
(§20.5).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors as accounts_errors
from eulen.accounts.credits import CreditService, refusal_error
from eulen.accounts.ledger import Purpose, reservation_for
from eulen.accounts.metering import Action
from eulen.accounts.models import Language, ReasoningTemperature, User
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import context as agent_context
from eulen.agent.models import CouncilSession, CouncilStage, CouncilStatus, CouncilTake
from eulen.chat.streaming import (
    GenerationStream,
    NotificationStream,
    cancelled,
    done,
    error,
)
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController
from eulen.inference.client import InferenceClient, InferenceRequest
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.metered import ceiling_bound, request_bound
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningEffort, effort_for
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import count_messages
from eulen.inference.wire import Message as WireMessage
from eulen.inference.wire import serialise
from eulen.retention.models import NotificationCategory
from eulen.retention.notifications import Notifier

logger = logging.getLogger(__name__)

PANELIST_ROLES: Final[tuple[str, ...]] = (
    "You are one of several independent thinkers asked this question separately, with "
    "no knowledge of what the others will say. Answer rigorously and carefully, "
    "favouring precision over breadth — you would rather be narrowly right than "
    "broadly plausible.",
    "You are one of several independent thinkers asked this question separately, with "
    "no knowledge of what the others will say. Answer by looking for what is easy to "
    "miss — an assumption worth questioning, an angle a straightforward reading would "
    "skip.",
    "You are one of several independent thinkers asked this question separately, with "
    "no knowledge of what the others will say. Answer practically, oriented toward "
    "what the student can actually do or conclude from this.",
    "You are one of several independent thinkers asked this question separately, with "
    "no knowledge of what the others will say. Answer by stress-testing the obvious "
    "response — where would it break, what would a skeptic say.",
)
"""§13.2's "same committed base model given different roles/framings" (§13.3), as the
trailing message each panelist's request differs by. Four archetypes because
`council_panelist_count` defaults to four; a deployment that raises the count cycles
through these rather than needing a fifth distinct voice, which costs nothing more —
the framings are meant to be genuinely different postures, not an enumeration that
must grow with the count."""

REVIEW_INSTRUCTION_TEMPLATE: Final = (
    "Here is how the other independent takes on this same question answered it:\n\n"
    "{others}\n\n"
    "Review them — not your own answer, which is not shown here again. What is strong "
    "in what they said, what is missing, and what would you push back on? Be specific "
    "and brief."
)

SYNTHESIS_INSTRUCTION: Final = (
    "Several independent takes on the student's question were produced and each was "
    "reviewed by the others. Here is the full deliberation:\n\n{deliberation}\n\n"
    "Write the final answer to the student's question in your own voice, as yourself "
    "— not as a summary of a discussion and not naming any participant. Combine what "
    "was strong across the takes, resolve what they disagreed on where you can, and "
    "be honest about what remains genuinely uncertain."
)


def _panelist_role(index: int) -> str:
    return PANELIST_ROLES[index % len(PANELIST_ROLES)]


def _estimate(messages: tuple[WireMessage, ...], metering: CreditService) -> int:
    return input_bound(
        count_messages(
            serialise(
                messages,
                attachment_byte_budget=metering.settings.inference_attachment_byte_budget,
            )
        )
    )


def opening_hold(
    metering: CreditService,
    client: InferenceClient,
    *,
    language: Language,
    question: str,
    dial: ReasoningTemperature,
    at: datetime,
    context: tuple[WireMessage, ...] = (),
) -> Decimal:
    """What one Council session holds before its first call: all of it, at its bound.

    Takes read the shared prefix and one role; each review reads the prefix and every other
    take, each at most the take's output cap; the synthesis reads the prefix and every take
    and review. Refunded down to what the session cost. Where the session was grounded in a
    conversation, its recent messages are part of the shared prefix and so part of the bound.
    """
    panelists = metering.settings.council_panelist_count
    prefix: tuple[WireMessage, ...] = (region_a(language), *context, WireMessage.user(question))
    take_effort = effort_for(Purpose.COUNCIL_TAKE, dial)
    synthesis_effort = effort_for(Purpose.COUNCIL_SYNTHESIS, dial)
    cap = client.max_output_tokens(take_effort)

    total = Decimal(0)
    for index in range(panelists):
        total += request_bound(
            metering,
            client,
            InferenceRequest(
                messages=(*prefix, WireMessage.user(_panelist_role(index))),
                purpose=Purpose.COUNCIL_TAKE,
                effort=take_effort,
            ),
            at,
        )
    review_prompt = (*prefix, WireMessage.user(REVIEW_INSTRUCTION_TEMPLATE.format(others="")))
    total += panelists * ceiling_bound(
        metering,
        client,
        input_tokens=_estimate(review_prompt, metering) + (panelists - 1) * cap,
        effort=take_effort,
        at=at,
    )
    synthesis_prompt = (*prefix, WireMessage.user(SYNTHESIS_INSTRUCTION.format(deliberation="")))
    total += ceiling_bound(
        metering,
        client,
        input_tokens=_estimate(synthesis_prompt, metering) + 2 * panelists * cap,
        effort=synthesis_effort,
        at=at,
    )
    return hold_credits(usd_of(total))


async def start(
    session: AsyncSession,
    *,
    user: User,
    subscription: Subscription,
    question: str,
    credit_service: CreditService,
    client: InferenceClient,
    settings: AppSettings,
    thread_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> CouncilSession:
    """Reserve and open one Council session (§13.2, §18.5).

    Escape-exclusivity and the general-pool admission are both enforced by
    `credit_service.reserve` refusing before any reservation is taken — the same
    "refuses before the block is entered" property `MeteredInference.turn` documents,
    reused manually here for the reason `deep_research.py`'s own docstring gives:
    settlement, not release, is what a run's real cost needs.

    Where `thread_id` is given, the thread's recent messages are read as context and are part
    of the session's hold — the same conversation context Deep Research carries (§13.2,
    founder 2026-10-13). The route has already proved the caller may read that thread.
    """
    moment = now if now is not None else datetime.now(UTC)
    dial = user.council_reasoning_default
    effort = effort_for(Purpose.COUNCIL_TAKE, dial)

    context: tuple[WireMessage, ...] = ()
    if thread_id is not None:
        context = await agent_context.conversation(
            session,
            thread_id,
            author_id=user.id,
            limit=settings.agent_context_max_messages,
        )

    admission = await credit_service.reserve(
        session,
        subscription,
        action=Action.COUNCIL_DELIBERATION,
        now=moment,
        hold=opening_hold(
            credit_service,
            client,
            language=user.preferred_language,
            question=question,
            dial=dial,
            at=moment,
            context=context,
        ),
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    council_session = CouncilSession(
        user_id=user.id,
        question=question,
        thread_id=thread_id,
        status=CouncilStatus.QUEUED,
        reasoning_effort=effort.value,
        # The dial the whole-session hold was computed at, captured here so the worker serves
        # exactly what was held and charged for (founder, 2026-10-13;
        # `council_sessions.reasoning_temperature`).
        reasoning_temperature=dial.value,
        reservation_id=admission.reservation.id,
        credits_reserved=admission.reservation.credits,
    )
    session.add(council_session)
    await session.flush()
    return council_session


class RunCollaborators:
    """The worker-process collaborators one Council session needs."""

    def __init__(
        self,
        *,
        database: Database,
        client: InferenceClient,
        structured: StructuredOutput,
        admission: AdmissionController,
        credit_service: CreditService,
        stream: GenerationStream,
        notifications: NotificationStream,
        notifier: Notifier,
        settings: AppSettings,
    ) -> None:
        self.database = database
        self.client = client
        self.structured = structured
        self.admission = admission
        self.credits = credit_service
        self.stream = stream
        self.notifications = notifications
        self.notifier = notifier
        self.settings = settings


async def execute(session_id: uuid.UUID, collaborators: RunCollaborators) -> None:
    """The worker job body: takes, reviews, synthesis, settle."""
    async with collaborators.database.session() as session:
        # Locked for the `queued` → `running` move, as `deep_research.execute` is: the start
        # route closes a session its dispatch never delivered under the same lock.
        council_session = await session.get(CouncilSession, session_id, with_for_update=True)
        if council_session is None or council_session.status not in (
            CouncilStatus.QUEUED,
            CouncilStatus.RUNNING,
        ):
            return
        user = await session.get(User, council_session.user_id)
        if user is None or council_session.reservation_id is None:  # pragma: no cover
            return
        # From the ledger, which alone records whether overage paid — see
        # `deep_research.execute` for what rebuilding it with `from_overage=False` cost.
        reservation = await reservation_for(session, council_session.reservation_id)
        if reservation is None:
            council_session.status = CouncilStatus.FAILED
            council_session.finished_at = datetime.now(UTC)
            await session.flush()
            return
        subscription = await resolve_subscription(session, council_session.user_id)
        council_session.status = CouncilStatus.RUNNING
        await session.flush()
        user_id = council_session.user_id
        question = council_session.question
        thread_id = council_session.thread_id
        # The dial the whole-session hold was computed at, not the student's current one: a change
        # between the request and this attempt must not make the session serve an intensity its
        # hold does not cover (founder, 2026-10-13). A session written before this column falls
        # back to the live dial, which is the behaviour it always had.
        dial = (
            ReasoningTemperature(council_session.reasoning_temperature)
            if council_session.reasoning_temperature is not None
            else user.council_reasoning_default
        )
        language = user.preferred_language
        # The conversation the session was grounded in, if any, read at execution time under
        # the same boundaries Deep Research's context has (`eulen/agent/context`).
        context: tuple[WireMessage, ...] = ()
        if thread_id is not None:
            context = await agent_context.conversation(
                session,
                thread_id,
                author_id=user_id,
                limit=collaborators.settings.agent_context_max_messages,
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
    settings = collaborators.settings
    panelist_count = settings.council_panelist_count
    prefix: tuple[WireMessage, ...] = (region_a(language), *context, WireMessage.user(question))
    effort = effort_for(Purpose.COUNCIL_TAKE, dial)

    stopped = False
    try:
        # No action may outlive its hold (`admitted_work_ceiling`): one still working when
        # `release_stranded` reached it would have its credits returned under it. Running
        # out is a provider failure like any other, closed by the handler below.
        async with asyncio.timeout(
            collaborators.credits.seconds_left(reservation, datetime.now(UTC))
        ):
            # §13.2, founder 2026-10-13: a session the student cancels stops at the next stage
            # boundary rather than being cut off mid-call, and the work it had already done is
            # what it costs (§18.5). Checked before each stage, so a cancel landing while one
            # stage's calls are in flight is honoured before the next stage's calls start.
            stopped = await _cancelled(collaborators.database, session_id)

            takes: tuple[tuple[str, str, uuid.UUID], ...] = ()
            if not stopped:
                takes = _settled(
                    await asyncio.gather(
                        *(
                            _take(turn, prefix=prefix, effort=effort, role=_panelist_role(index))
                            for index in range(panelist_count)
                        ),
                        return_exceptions=True,
                    )
                )
                await _record(
                    collaborators.database,
                    session_id,
                    stage=CouncilStage.TAKE,
                    entries=tuple(
                        (index, role, content, call_id)
                        for index, (role, content, call_id) in enumerate(takes)
                    ),
                )
                stopped = await _cancelled(collaborators.database, session_id)

            reviews: tuple[tuple[str, str, uuid.UUID], ...] = ()
            if not stopped:
                reviews = _settled(
                    await asyncio.gather(
                        *(
                            _review(turn, prefix=prefix, effort=effort, index=index, takes=takes)
                            for index in range(panelist_count)
                        ),
                        return_exceptions=True,
                    )
                )
                await _record(
                    collaborators.database,
                    session_id,
                    stage=CouncilStage.REVIEW,
                    entries=tuple(
                        (index, role, content, call_id)
                        for index, (role, content, call_id) in enumerate(reviews)
                    ),
                )
                stopped = await _cancelled(collaborators.database, session_id)

            if not stopped:
                synthesis_text, synthesis_id = await _synthesise(
                    turn, prefix=prefix, dial=dial, takes=takes, reviews=reviews
                )
                await _record(
                    collaborators.database,
                    session_id,
                    stage=CouncilStage.SYNTHESIS,
                    entries=((None, None, synthesis_text, synthesis_id),),
                )
                stopped = await _cancelled(collaborators.database, session_id)

            if stopped:
                await _terminate(collaborators.database, session_id, status=CouncilStatus.CANCELLED)
                await collaborators.stream.publish(
                    str(session_id), cancelled(target_id=str(session_id))
                )
            else:
                await _terminate(collaborators.database, session_id, status=CouncilStatus.COMPLETED)
                await collaborators.stream.publish(
                    str(session_id), done(message_id=str(session_id))
                )

    except BaseException:
        logger.exception("Council session failed", extra={"council_session_id": str(session_id)})
        await _terminate(collaborators.database, session_id, status=CouncilStatus.FAILED)
        await collaborators.stream.publish(
            str(session_id), error(accounts_errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
        )
        # Failed on Eulen's or the provider's side: nothing is charged, and what the session
        # had cost is recorded as Eulen's (§20.5).
        async with collaborators.database.session() as session:
            await collaborators.credits.release(
                session,
                subscription,
                reservation=reservation,
                calls=turn.recorded,
                at=datetime.now(UTC),
            )
        raise
    else:
        async with collaborators.database.session() as session:
            await collaborators.credits.settle(
                session,
                subscription,
                reservation=reservation,
                calls=turn.recorded,
                at=datetime.now(UTC),
            )
        if stopped:
            # A cancelled session delivered no answer, so the `council_ready` notification —
            # which says a session is ready to read — has nothing to be about.
            return
        # §17.4's `council_ready`: a **durable** notification, not only a stream event. A session
        # finishes minutes after it was started and the student may well have closed the tab,
        # which is exactly the case §17.4 requires a durable row for.
        #
        # **On success only.** It was raised from a `finally`, so a session that failed and was
        # refunded still told the student "your Council session is ready" (§26.3) — a claim about
        # a session that did not complete. It belongs where the session actually finished.
        await collaborators.notifier.raise_for(
            user_id,
            category=NotificationCategory.COUNCIL_READY,
            payload={"council_session_id": str(session_id)},
            at=datetime.now(UTC),
        )


async def _cancelled(database: Database, session_id: uuid.UUID) -> bool:
    """Whether the student has cancelled this session since the last stage boundary.

    Read fresh every time rather than cached: the cancel route writes the status under the row's
    lock while the worker is between calls, so a value read once could never see the change."""
    async with database.session() as session:
        status = await session.scalar(
            select(CouncilSession.status).where(CouncilSession.id == session_id)
        )
    return status is CouncilStatus.CANCELLED


async def _terminate(database: Database, session_id: uuid.UUID, *, status: CouncilStatus) -> None:
    """Move a session to a terminal state, without overwriting one already set.

    The cancel route takes the row under the same lock this does, so a session the student
    cancelled is never rewritten to `completed` by the attempt that was still finishing — the two
    transitions race for one row and the first wins (`deep_research._finish`, same reason)."""
    async with database.session() as session:
        found = await session.get(CouncilSession, session_id, with_for_update=True)
        if found is None:
            return
        if found.status is not status and found.status in (
            CouncilStatus.COMPLETED,
            CouncilStatus.CANCELLED,
            CouncilStatus.FAILED,
        ):
            return
        found.status = status
        found.finished_at = datetime.now(UTC)
        await session.flush()


async def _take(
    turn: MeteredTurn, *, prefix: tuple[WireMessage, ...], effort: ReasoningEffort, role: str
) -> tuple[str, str, uuid.UUID]:
    """One independent panelist's first-pass answer (§13.2 step 2, §13.3)."""
    call_id = uuid.uuid4()
    request = InferenceRequest(
        messages=(*prefix, WireMessage.user(role)),
        purpose=Purpose.COUNCIL_TAKE,
        effort=effort,
    )
    completion = await turn.complete(request)
    return role, completion.message.content, call_id


async def _review(
    turn: MeteredTurn,
    *,
    prefix: tuple[WireMessage, ...],
    effort: ReasoningEffort,
    index: int,
    takes: tuple[tuple[str, str, uuid.UUID], ...],
) -> tuple[str, str, uuid.UUID]:
    """One panelist reviewing every *other* take (§13.2 step 3)."""
    own_role = _panelist_role(index)
    others = "\n\n".join(
        f"Take {position + 1}: {content}"
        for position, (_, content, _) in enumerate(takes)
        if position != index
    )
    call_id = uuid.uuid4()
    request = InferenceRequest(
        messages=(*prefix, WireMessage.user(REVIEW_INSTRUCTION_TEMPLATE.format(others=others))),
        purpose=Purpose.COUNCIL_REVIEW,
        effort=effort,
    )
    completion = await turn.complete(request)
    return own_role, completion.message.content, call_id


async def _synthesise(
    turn: MeteredTurn,
    *,
    prefix: tuple[WireMessage, ...],
    dial: ReasoningTemperature,
    takes: tuple[tuple[str, str, uuid.UUID], ...],
    reviews: tuple[tuple[str, str, uuid.UUID], ...],
) -> tuple[str, uuid.UUID]:
    """§13.2 step 4: one final pass, in Eulen's own voice."""
    deliberation = "\n\n".join(
        (
            "\n\n".join(f"Take: {content}" for _, content, _ in takes),
            "\n\n".join(f"Review: {content}" for _, content, _ in reviews),
        )
    )
    instruction = SYNTHESIS_INSTRUCTION.format(deliberation=deliberation)
    request = InferenceRequest(
        messages=(*prefix, WireMessage.user(instruction)),
        purpose=Purpose.COUNCIL_SYNTHESIS,
        effort=effort_for(Purpose.COUNCIL_SYNTHESIS, dial),
    )
    completion = await turn.complete(request)
    return completion.message.content, uuid.uuid4()


def _settled(
    results: Sequence[object],
) -> tuple[tuple[str, str, uuid.UUID], ...]:
    """One concurrent stage's successful results, or its first failure.

    **The failure is raised only once every sibling has finished.** `asyncio.gather`'s default
    propagates the first exception immediately, while the other calls are still running; the hold
    is then released before those calls are recorded on the `Turn`, so their cost is lost from the
    ledger the release prices (§18.6). Waiting for all of them and raising afterwards keeps every
    call a stage made on the settlement that closes it.
    """
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return tuple(cast("tuple[str, str, uuid.UUID]", result) for result in results)


async def _record(
    database: Database,
    session_id: uuid.UUID,
    *,
    stage: CouncilStage,
    entries: tuple[tuple[int | None, str | None, str, uuid.UUID], ...],
) -> None:
    async with database.session() as session:
        for position, agent_role, content, call_id in entries:
            session.add(
                CouncilTake(
                    session_id=session_id,
                    stage=stage,
                    position=position,
                    agent_role=agent_role,
                    content=content,
                    generation_id=call_id,
                )
            )
        await session.flush()


__all__ = [
    "PANELIST_ROLES",
    "REVIEW_INSTRUCTION_TEMPLATE",
    "SYNTHESIS_INSTRUCTION",
    "RunCollaborators",
    "execute",
    "opening_hold",
    "start",
]
