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
from collections.abc import Awaitable, Iterable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final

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
from eulen.agent.models import CouncilSession, CouncilStage, CouncilStatus, CouncilTake
from eulen.chat.streaming import GenerationStream, NotificationStream, done, error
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


PANELIST_LABELS: Final[tuple[str, ...]] = (
    "precision",
    "lateral",
    "practical",
    "skeptic",
)
"""A short name for each of §13.3's four postures, stored and returned as `agent_role`.

**The label, never the prompt.** §13.2's take prompt text is Eulen's own framing of a
panelist; storing it on the row and returning it from the API put Eulen's internal
instruction to the model in front of the student — exactly the implementation detail
§26.3's no-internal-disclosure rule and this module's own synthesis constraint keep out of
the answer. The label names the posture for a reader; the prompt stays in the request."""


def _panelist_role(index: int) -> str:
    return PANELIST_ROLES[index % len(PANELIST_ROLES)]


def _panelist_label(index: int) -> str:
    return PANELIST_LABELS[index % len(PANELIST_LABELS)]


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
) -> Decimal:
    """What one Council session holds before its first call: all of it, at its bound.

    Takes read the shared prefix and one role; each review reads the prefix and every other
    take, each at most the take's output cap; the synthesis reads the prefix and every take
    and review. Refunded down to what the session cost.
    """
    panelists = metering.settings.council_panelist_count
    prefix: tuple[WireMessage, ...] = (region_a(language), WireMessage.user(question))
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
    idempotency_key: str | None = None,
    now: datetime | None = None,
) -> CouncilSession:
    """Reserve and open one Council session (§13.2, §18.5).

    Escape-exclusivity and the general-pool admission are both enforced by
    `credit_service.reserve` refusing before any reservation is taken — the same
    "refuses before the block is entered" property `MeteredInference.turn` documents,
    reused manually here for the reason `deep_research.py`'s own docstring gives:
    settlement, not release, is what a run's real cost needs.

    **A retried request with the same `idempotency_key` is the same session** (§26.3): the
    existing session is returned before any hold is taken, so a double-click convenes one
    Council and holds one reservation, not two.
    """
    if idempotency_key is not None:
        # Locked before the key is looked up, so two retries arriving at once serialise: the
        # second waits for the first's session to commit and finds it, rather than both
        # missing it and racing the unique constraint to a `500` (the same row
        # `deep_research.start` locks for the same reason).
        await session.execute(select(User.id).where(User.id == user.id).with_for_update())
        existing = (
            (
                await session.execute(
                    select(CouncilSession).where(
                        CouncilSession.user_id == user.id,
                        CouncilSession.idempotency_key == idempotency_key,
                    )
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            return existing

    moment = now if now is not None else datetime.now(UTC)
    dial = user.council_reasoning_default
    effort = effort_for(Purpose.COUNCIL_TAKE, dial)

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
        ),
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    council_session = CouncilSession(
        user_id=user.id,
        question=question,
        status=CouncilStatus.QUEUED,
        reasoning_effort=effort.value,
        idempotency_key=idempotency_key,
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
        # From the session's own row, not the live preference: the hold was taken at this
        # effort, so the session must run at this effort. Reading the current dial here let a
        # student raise it between start and run — the run would then call above the hold it
        # was admitted against, and the difference could exceed the reservation.
        effort = ReasoningEffort(council_session.reasoning_effort)
        language = user.preferred_language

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
    prefix: tuple[WireMessage, ...] = (region_a(language), WireMessage.user(question))

    try:
        # No action may outlive its hold (`admitted_work_ceiling`): one still working when
        # `release_stranded` reached it would have its credits returned under it. Running
        # out is a provider failure like any other, closed by the handler below.
        async with asyncio.timeout(
            collaborators.credits.seconds_left(reservation, datetime.now(UTC))
        ):
            takes = tuple(
                await _all_or_cancel(
                    _take(turn, prefix=prefix, effort=effort, index=index)
                    for index in range(panelist_count)
                )
            )
            await _record(
                collaborators.database, session_id, stage=CouncilStage.TAKE, entries=takes
            )

            reviews = tuple(
                await _all_or_cancel(
                    _review(turn, prefix=prefix, effort=effort, index=index, takes=takes)
                    for index in range(panelist_count)
                )
            )
            await _record(
                collaborators.database, session_id, stage=CouncilStage.REVIEW, entries=reviews
            )

            synthesis_text, synthesis_id = await _synthesise(
                turn, prefix=prefix, effort=effort, takes=takes, reviews=reviews
            )
            await _record(
                collaborators.database,
                session_id,
                stage=CouncilStage.SYNTHESIS,
                entries=((None, synthesis_text, synthesis_id),),
            )

            async with collaborators.database.session() as session:
                finished = await session.get(CouncilSession, session_id)
                if finished is not None:
                    finished.status = CouncilStatus.COMPLETED
                    finished.finished_at = datetime.now(UTC)
                    await session.flush()
            await collaborators.stream.publish(str(session_id), done(message_id=str(session_id)))

    except BaseException:
        logger.exception("Council session failed", extra={"council_session_id": str(session_id)})
        async with collaborators.database.session() as session:
            failed = await session.get(CouncilSession, session_id)
            if failed is not None:
                failed.status = CouncilStatus.FAILED
                failed.finished_at = datetime.now(UTC)
                await session.flush()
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
        # §17.4's `council_ready`: a **durable** notification, not only a stream event.
        # A session finishes minutes after it was started and the student may well have
        # closed the tab, which is exactly the case §17.4 requires a durable row for.
        #
        # On the success path alone. A failed session is released, not delivered, and a
        # "your Council session is ready" row for a session with no answer sends a student
        # to read a deliberation that does not exist; §14.3's honest-degradation rule applies
        # to §17.4's categories too.
        await collaborators.notifier.raise_for(
            user_id,
            category=NotificationCategory.COUNCIL_READY,
            payload={"council_session_id": str(session_id)},
            at=datetime.now(UTC),
        )


async def _all_or_cancel[T](coroutines: Iterable[Awaitable[T]]) -> tuple[T, ...]:
    """Await every one concurrently, and if any fails, cancel the rest before re-raising.

    §13.2 step 2's takes and step 3's reviews are issued together. A bare `gather` leaves
    the siblings running when one raises, so a failed stage kept calling the provider —
    `council_panelist_count` calls the student is neither shown nor fairly charged for, on
    a session that is about to be released whole. Cancelling the survivors stops the calls
    the failure made pointless, and the original exception is what propagates, so the
    caller's `except` still sees the provider error rather than a cancellation.
    """
    tasks = [asyncio.ensure_future(coroutine) for coroutine in coroutines]
    try:
        return tuple(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        # Let the cancellations unwind so their connections close before the failure leaves
        # this frame. Exceptions are absorbed: the first one is the real cause, already on
        # its way out.
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _take(
    turn: MeteredTurn, *, prefix: tuple[WireMessage, ...], effort: ReasoningEffort, index: int
) -> tuple[str, str, str | None]:
    """One independent panelist's first-pass answer (§13.2 step 2, §13.3)."""
    request = InferenceRequest(
        messages=(*prefix, WireMessage.user(_panelist_role(index))),
        purpose=Purpose.COUNCIL_TAKE,
        effort=effort,
    )
    completion = await turn.complete(request)
    return _panelist_label(index), completion.message.content, completion.provider_request_id


async def _review(
    turn: MeteredTurn,
    *,
    prefix: tuple[WireMessage, ...],
    effort: ReasoningEffort,
    index: int,
    takes: tuple[tuple[str, str, str | None], ...],
) -> tuple[str, str, str | None]:
    """One panelist reviewing every *other* take (§13.2 step 3).

    Each other take is named by its panelist's own label rather than by a positional
    "Take N", so the review's reference to what it is reviewing survives however the rows
    are later read back and displayed.
    """
    own_label = _panelist_label(index)
    others = "\n\n".join(
        f"{label}: {content}"
        for position, (label, content, _) in enumerate(takes)
        if position != index
    )
    request = InferenceRequest(
        messages=(*prefix, WireMessage.user(REVIEW_INSTRUCTION_TEMPLATE.format(others=others))),
        purpose=Purpose.COUNCIL_REVIEW,
        effort=effort,
    )
    completion = await turn.complete(request)
    return own_label, completion.message.content, completion.provider_request_id


async def _synthesise(
    turn: MeteredTurn,
    *,
    prefix: tuple[WireMessage, ...],
    effort: ReasoningEffort,
    takes: tuple[tuple[str, str, str | None], ...],
    reviews: tuple[tuple[str, str, str | None], ...],
) -> tuple[str, str | None]:
    """§13.2 step 4: one final pass, in Eulen's own voice.

    `effort` is the effort the session was admitted at — the same one its takes and reviews
    ran at — rather than a dial read afresh, so the synthesis cannot exceed the hold the
    session took for it (§13.4, §18.5)."""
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
        effort=effort,
    )
    completion = await turn.complete(request)
    return completion.message.content, completion.provider_request_id


async def _record(
    database: Database,
    session_id: uuid.UUID,
    *,
    stage: CouncilStage,
    entries: tuple[tuple[str | None, str, str | None], ...],
) -> None:
    """Write one stage's rows, each with its own ordinal.

    `ordinal` is the entry's position in `entries`, which is the model's own order — the
    order the review prompts name and the client must read back. Rows written in one
    transaction share `created_at` (Postgres `now()` is the transaction's start), so ordering
    by `created_at` alone left the display order to the database's choice; the ordinal is
    what makes it the order they were generated in.
    """
    async with database.session() as session:
        for ordinal, (agent_role, content, provider_request_id) in enumerate(entries):
            session.add(
                CouncilTake(
                    session_id=session_id,
                    stage=stage,
                    ordinal=ordinal,
                    agent_role=agent_role,
                    content=content,
                    provider_request_id=provider_request_id,
                )
            )
        await session.flush()


__all__ = [
    "PANELIST_LABELS",
    "PANELIST_ROLES",
    "REVIEW_INSTRUCTION_TEMPLATE",
    "SYNTHESIS_INSTRUCTION",
    "RunCollaborators",
    "execute",
    "opening_hold",
    "start",
]
