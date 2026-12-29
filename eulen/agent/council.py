"""Council — independent takes, cross-review, first-person synthesis (§13), as a mode of Chat.

## Model Experience

**Model-visible text:** the shared question, replayed unchanged for every stage, behind the
instructions of the skills the session follows (`services.skills.fold`); one trailing message per
panelist at the take stage — its role (`PANELIST_ROLES`) and `CONCLUSION_INSTRUCTION`; at the
review stage, each other panelist's take and `REVIEW_NOTE_INSTRUCTION`; and
`SYNTHESIS_INSTRUCTION` at the last. Before the first take, where the student left a skill
category free, one selection call (`services.skills.selection_request`).

**Token effect:** the most token-hungry surface in the product (§13.3) —
`council_panelist_count` independent takes, the same number of cross-reviews, and one
synthesis pass, all at the student's own Council reasoning setting (§13.4). Charged exactly
what those calls cost at catalogued prices (§18.6), like every other action. Each skill the session
follows adds its body (468 to 550 tokens) to the shared question every call rereads, and the
selection call, at the internal level, is region A, the question and 276 tokens of menu. The
closing sentence a take and a review write for the student's trail (`council_trail`) adds 53
input tokens to each take (`CONCLUSION_INSTRUCTION`) and 57 to each review
(`REVIEW_NOTE_INSTRUCTION`) — 440 a session at the default panel, measured with
`inference.tokens.count_text` — and one sentence of output to each, never a separate call. It
is cut from what is stored, so the reviews and the synthesis do not reread it. Where a call's
text holds Chinese characters it was not given, at most four short calls write those passages
again (`chat.script_guard`): 1 of 213 recorded Council answers.

**KV cache effect:** this is §32.32's whole point. **Panelists differ by a trailing
message, never by system prompt** — every take request replays the identical
`(region A, region C, question)` prefix and appends one different final message, so N-1 of the
N takes read that shared prefix from the provider's cache instead of paying full price for it N
times over. The closing-sentence instructions join those trailing messages and change no prefix.

---

**Asked in a thread, answered in it** (founder, 2026-12-15, superseding §13.1's "independent,
top-level surface... not a mode inside Chat"). A student turns Council on in a thread's composer
and asks; the session reads that thread's recent conversation as region C, deliberates in the
background, shows its work on its own stream as an activity trail (`council_trail`), and
delivers its answer into the thread as an assistant message in the transaction that completes it.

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

**One hold for the whole session, as predicted** (`opening_hold`, §18.5, §32.108). A Council
half-run has no answer to give, so it is held whole before its first call, and charged exactly
what it cost when it finishes. For the same reason it is refused at the start where the
student's 31-day ceiling could not let all its reviews out at once (`reviews_bound`), and one
whose room something else took meanwhile fails at once: the ceiling lifts over days. A session
that fails on Eulen's or the provider's side is released and its calls recorded as Eulen's
(§20.5).

## Durable, resumable, cancellable, and settled once

The same machinery as Deep Research (`runs.py`; see `deep_research.py`): one executor at a
time under a fenced lease; every call written to the ledger as it completes; the ending —
completed, cancelled or failed — one transaction that settles or releases the hold, and that
delivers the answer when it completes.

**Each take and each review is stored the moment it completes**, under its stage and
position and with its trail step, in one transaction fenced by the lease, so a session that is
interrupted resumes owing only the calls it has not made: the takes that finished are read back,
not asked again, the review stage starts from them, and the trail already shows them. A call that
was paid for and not kept is made again at Eulen's cost (`_lost`). The stored
`reasoning_effort` is the setting the hold was sized for and the setting every call runs at,
whatever the student's dial says by the time the session starts. When one call of a concurrent
stage fails, its siblings are cancelled rather than left running unrecorded.

**Chinese characters a call was not given are written again before its text is kept**
(`_written`, `chat.script_guard`, §32.154): a take, a review and the synthesis are each checked
whole against what that call was sent, so a slip reaches neither the trail, the calls that read
it, nor the answer. A session Chinese belongs in is not checked (`script_guard.belongs`). The
rewriting call is the session's own cost, under the stage's purpose; a session resumed after one
counts it among the calls made before the claim and not kept (`_lost`), which are Eulen's.

**The answer streams once delivered.** The synthesis is never streamed as it is written: after
the transaction that delivers it, it is published on the session's stream as `delta`s, then
`done` with the message's id, as a Deep Research report is (`trail.stream_delivered`).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Protocol

from sqlalchemy import ColumnElement, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors as accounts_errors
from eulen.accounts.credits import CreditService, refusal_error
from eulen.accounts.ledger import (
    Purpose,
    Reservation,
    absorb_lines,
    lock_account,
    reservation_for,
)
from eulen.accounts.metering import Action, LedgerLine
from eulen.accounts.models import Language, User
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import context as agent_context
from eulen.agent import council_trail, runs, trail
from eulen.agent.checkpoint import message_from_json, message_to_json
from eulen.agent.council_trail import CouncilTrailKind
from eulen.agent.models import CouncilSession, CouncilStage, CouncilStatus, CouncilTake
from eulen.agent.runs import Outcome
from eulen.agent.toolloop import StopRequestedError
from eulen.chat import script_guard
from eulen.chat import service as chat_service
from eulen.chat.models import Thread
from eulen.chat.streaming import (
    Event,
    GenerationStream,
    ThreadActivity,
    council_progress,
    council_trail_event,
    done,
    error,
    stopped,
)
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController
from eulen.inference.client import (
    CostCeilingReachedError,
    InferenceClient,
    InferenceRequest,
    answer_of,
)
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.metered import call_bound, predicted_cost, request_prediction
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import effort_for
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import count_prompt
from eulen.inference.wire import Message as WireMessage
from eulen.inference.wire import serialise
from eulen.knowledge.text import query_language
from eulen.services import skills as skill_library
from eulen.services.models import Notification, NotificationCategory
from eulen.services.notifications import Notifier
from eulen.services.skills import Selection, Skill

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
    "what the person can actually do or conclude from this.",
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

CONCLUSION_INSTRUCTION: Final = (
    "End with a last line of its own that starts with Summary: and gives your conclusion as one "
    "plain sentence for the person, in the language of their question. In that sentence say "
    "nothing about yourself, about any other answer, or about how you reached it."
)
"""What a take writes for the student's trail (`council_trail.TakeStep.conclusion`): read and cut
from the take by `council_trail.split_conclusion`, so the reviews, the synthesis and a reader of
the take never see it, and shown only where `council_trail.shown_sentence` passes it."""

REVIEW_NOTE_INSTRUCTION: Final = (
    "End with a last line of its own that starts with Summary: and says in one plain sentence "
    "for the person, in the language of their question, where the question stands once the "
    "other answers are weighed. In that sentence name no answer and say nothing about yourself "
    "or about reviewing."
)
"""What a review writes for the student's trail (`council_trail.ReviewStep.note`), by
`CONCLUSION_INSTRUCTION`'s rules."""

SYNTHESIS_INSTRUCTION: Final = (
    "Several independent takes on the person's question were produced and each was "
    "reviewed by the others. Here is the full deliberation:\n\n{deliberation}\n\n"
    "Write the final answer to the person's question in your own voice, as yourself "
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


INSTRUCTION_ECHOES: Final = council_trail.echoes(
    *PANELIST_ROLES,
    REVIEW_INSTRUCTION_TEMPLATE.format(others=""),
    SYNTHESIS_INSTRUCTION.format(deliberation=""),
    CONCLUSION_INSTRUCTION,
    REVIEW_NOTE_INSTRUCTION,
)
"""Every run of words a take or review was instructed with: a sentence for the student that
repeats one is the instruction speaking, and is withheld (`shown_sentence`). Eulen's Council
instructions are English only, so there is no Arabic counterpart to add."""


def shown_sentence(said: str, *, language: str) -> str | None:
    """A take's or review's closing sentence as the student is shown it, or `None`
    (`council_trail.shown_sentence`, with this module's own instructions as what it may not
    repeat)."""
    return council_trail.shown_sentence(said, language=language, instructions=INSTRUCTION_ECHOES)


def _panelist_role(index: int) -> str:
    return PANELIST_ROLES[index % len(PANELIST_ROLES)]


def take_message(index: int) -> str:
    """The trailing message panelist `index`'s take differs by: its role, then what it writes for
    the student's trail."""
    return f"{_panelist_role(index)}\n\n{CONCLUSION_INSTRUCTION}"


def review_message(others: str) -> str:
    return f"{REVIEW_INSTRUCTION_TEMPLATE.format(others=others)}\n\n{REVIEW_NOTE_INSTRUCTION}"


def _panelist_label(index: int) -> str:
    return PANELIST_LABELS[index % len(PANELIST_LABELS)]


def _estimate(messages: tuple[WireMessage, ...], metering: CreditService) -> int:
    return input_bound(
        count_prompt(
            serialise(
                messages,
                attachment_byte_budget=metering.settings.inference_attachment_byte_budget,
            ),
            effort=None,
        )
    )


def opening_hold(
    metering: CreditService,
    client: InferenceClient,
    *,
    language: Language,
    question: str,
    dial: str,
    at: datetime,
    context: Sequence[WireMessage] = (),
    skills: Sequence[Skill] = (),
) -> Decimal:
    """What one Council session holds before its first call: all of it, as predicted (§32.108).

    **The question is held as the calls will send it, at its largest** (§15.6): with the student's
    `skills` and, for any category they left free, the longest instruction Eulen could add
    (`services.skills.worst_case`) folded ahead of it — and with the selection call that would add
    it, where a category is free.

    **From whole sessions where they were measured**, the held quantile of what they cost
    (`HOLD_QUANTILE`, the costliest session until a level has 66 of them, §32.109). A
    question or a grounding conversation longer than the measured ones adds what every call
    rereads. Refunded down to what the session cost, and what a call can cost at worst is checked
    as it leaves.

    A level no session was measured at is built call by call: takes read the shared prefix and
    one role, each review the prefix and every other take, the synthesis the prefix and every
    take and review, each at the size such calls have measurably been.
    """
    panelists = metering.settings.council_panelist_count
    choice = _selection(skills, language, question, context, metering, client)
    selection = (
        request_prediction(metering, client, choice.request, at)
        if choice.request is not None
        else Decimal(0)
    )
    held_question = skill_library.fold(choice.held, question)
    prefix: tuple[WireMessage, ...] = (
        region_a(language),
        *context,
        WireMessage.user(held_question),
    )
    take_effort = effort_for(Purpose.COUNCIL_TAKE, dial, client.levels)
    synthesis_effort = effort_for(Purpose.COUNCIL_SYNTHESIS, dial, client.levels)
    measured = metering.predicted_session(f"council:{panelists}", take_effort, at)
    if measured is not None:
        usual = metering.predicted_input(Purpose.COUNCIL_TAKE.value, take_effort, at) or 0
        take_prompt = (*prefix, WireMessage.user(take_message(0)))
        longer = max(0, _estimate(take_prompt, metering) - usual)
        calls = 2 * panelists + 1
        return hold_credits(
            measured
            + metering.model_price(at).cost_usd(input_tokens=longer * calls)
            + usd_of(selection)
        )
    written = metering.predicted_output(
        Purpose.COUNCIL_TAKE.value,
        take_effort,
        cap=client.max_output_tokens(take_effort),
        at=at,
    )

    total = Decimal(0)
    for index in range(panelists):
        total += request_prediction(
            metering,
            client,
            InferenceRequest(
                messages=(*prefix, WireMessage.user(take_message(index))),
                purpose=Purpose.COUNCIL_TAKE,
                effort=take_effort,
            ),
            at,
        )
    review_prompt = (*prefix, WireMessage.user(review_message("")))
    total += panelists * predicted_cost(
        metering,
        client,
        input_tokens=_estimate(review_prompt, metering) + (panelists - 1) * written,
        purpose=Purpose.COUNCIL_REVIEW,
        effort=take_effort,
        at=at,
    )
    synthesis_prompt = (*prefix, WireMessage.user(SYNTHESIS_INSTRUCTION.format(deliberation="")))
    total += predicted_cost(
        metering,
        client,
        input_tokens=_estimate(synthesis_prompt, metering) + 2 * panelists * written,
        purpose=Purpose.COUNCIL_SYNTHESIS,
        effort=synthesis_effort,
        at=at,
    )
    return hold_credits(usd_of(total + selection))


def reviews_bound(
    metering: CreditService,
    client: InferenceClient,
    *,
    language: Language,
    question: str,
    dial: str,
    at: datetime,
    context: Sequence[WireMessage] = (),
    skills: Sequence[Skill] = (),
) -> Decimal:
    """The most a session needs at once: its reviews, which are out together, each at the most it
    can cost, once the takes they read are paid for. The room the student's 31-day ceiling must
    have for a session to start (§32.108), for the question at its largest, as its hold is."""
    panelists = metering.settings.council_panelist_count
    effort = effort_for(Purpose.COUNCIL_TAKE, dial, client.levels)
    choice = _selection(skills, language, question, context, metering, client)
    take = InferenceRequest(
        messages=(
            region_a(language),
            *context,
            WireMessage.user(skill_library.fold(choice.held, question)),
            WireMessage.user(take_message(0)),
        ),
        purpose=Purpose.COUNCIL_TAKE,
        effort=effort,
    )
    cap = client.max_output_tokens(effort)
    written = metering.predicted_output(Purpose.COUNCIL_TAKE.value, effort, cap=cap, at=at)
    review = call_bound(
        metering,
        input_tokens=_estimate(take.messages, metering) + (panelists - 1) * written,
        max_output_tokens=cap,
        at=at,
    )
    return panelists * (request_prediction(metering, client, take, at) + review)


def _selection(
    skills: Sequence[Skill],
    language: Language,
    question: str,
    context: Sequence[WireMessage],
    metering: CreditService,
    client: InferenceClient,
) -> Selection:
    """The session's skill selection: region A, its conversation, its question, where the
    student's own skills leave a category free (§15.6)."""
    return skill_library.selection(
        skills,
        language=language,
        content=question,
        levels=client.levels,
        output_bound=metering.settings.inference_max_output_tokens_router,
        context=context,
    )


async def start(
    session: AsyncSession,
    *,
    user: User,
    subscription: Subscription,
    thread_id: uuid.UUID,
    question: str,
    credit_service: CreditService,
    client: InferenceClient,
    now: datetime | None = None,
    idempotency_key: str | None = None,
    skills: Sequence[Skill] = (),
) -> CouncilSession:
    """Reserve and open one Council session in a thread (§13.2, §18.5).

    `skills` are the student's own choice, already checked (§15.6); stored on the session, and
    joined by Eulen's own pick for any category left free when the session first runs.

    Max-exclusivity and the general-pool admission are both enforced by
    `credit_service.reserve` refusing before any reservation is taken — the same
    "refuses before the block is entered" property `MeteredInference.turn` documents,
    reused manually here for the reason `deep_research.py`'s own docstring gives:
    settlement, not release, is what a run's real cost needs.

    The thread's recent messages travel with the question as region C (§13.2, founder
    2026-10-13) — the same context Deep Research carries, under the same boundaries
    (`eulen/agent/context.py`). They are read once, here, sized into the hold and kept on the
    session (`council_sessions.context`), so the calls send exactly what was held for. The caller
    has already proved the student may post in that thread (`chat.service.postable`), because the
    answer is delivered there: Council is a mode of Chat (founder, 2026-12-15).

    **A retried request with the same `idempotency_key` is the same session** (§26.3): the
    existing session is returned before any hold is taken, so a double-click convenes one
    Council and holds one reservation, not two.
    """
    # A blank key names no request.
    idempotency_key = idempotency_key or None
    if idempotency_key is not None:
        # Locked before the key is looked up, so two retries arriving at once serialise: the
        # second waits for the first's session to commit and finds it, rather than both missing
        # it and racing the unique constraint to a `500` (`deep_research.start` does the same).
        await lock_account(session, user.id)
        existing = await session.scalar(
            select(CouncilSession).where(
                CouncilSession.user_id == user.id,
                CouncilSession.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return existing
    moment = now if now is not None else datetime.now(UTC)
    dial = client.levels.resolve(user.council_reasoning_default)
    effort = effort_for(Purpose.COUNCIL_TAKE, dial, client.levels)
    context = await agent_context.conversation(
        session, thread_id, user=user, limit=credit_service.settings.agent_context_max_messages
    )

    admission = await credit_service.reserve(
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
            skills=skills,
        ),
        room=reviews_bound(
            credit_service,
            client,
            language=user.preferred_language,
            question=question,
            dial=dial,
            at=moment,
            context=context,
            skills=skills,
        ),
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    council_session = CouncilSession(
        user_id=user.id,
        thread_id=thread_id,
        question=question,
        status=CouncilStatus.QUEUED,
        reasoning_effort=effort,
        skills=skill_library.identifiers(skills),
        context=[message_to_json(message) for message in context] if context else None,
        idempotency_key=idempotency_key,
        reservation_id=admission.reservation.id,
        credits_reserved=admission.reservation.credits,
    )
    session.add(council_session)
    try:
        await session.flush()
    except BaseException:
        # The hold is committed already, and no session will name it.
        await asyncio.shield(credit_service.abandon(subscription, admission.reservation.id, moment))
        raise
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
        activity: ThreadActivity,
        notifier: Notifier,
        settings: AppSettings,
    ) -> None:
        self.database = database
        self.client = client
        self.structured = structured
        self.admission = admission
        self.credits = credit_service
        self.stream = stream
        self.activity = activity
        self.notifier = notifier
        self.settings = settings


async def request_cancel(
    metering: CreditService,
    session: AsyncSession,
    council_session: CouncilSession,
    subscription: Subscription,
    *,
    now: datetime | None = None,
) -> bool:
    """A student's Cancel. The caller holds the session's row lock.

    The same contract as `deep_research.request_cancel`: record the request, and close the
    session here when no executor is alive to see it. Returns whether it was closed here.
    """
    moment = now if now is not None else datetime.now(UTC)
    if council_session.status not in (CouncilStatus.QUEUED, CouncilStatus.RUNNING):
        return False
    if council_session.cancel_requested_at is None:
        council_session.cancel_requested_at = moment
    if runs.lease_is_live(council_session, moment):
        return False
    await _close_cancelled(metering, session, council_session, subscription, at=moment)
    return True


async def _close_cancelled(
    metering: CreditService,
    session: AsyncSession,
    council_session: CouncilSession,
    subscription: Subscription,
    *,
    at: datetime,
    turn: MeteredTurn | None = None,
) -> None:
    """Finish a session as cancelled, settling what it did. The caller holds the row lock."""
    council_session.status = CouncilStatus.CANCELLED
    council_session.finished_at = at
    runs.surrender(council_session)
    await runs.settle_or_release(metering, session, council_session, subscription, at=at, turn=turn)


class Channels(Protocol):
    """The two streams a session's start and ending are announced on — carried by a worker's
    `RunCollaborators` and by the API process's `AgentRuntime` alike, because a Cancel the route
    itself carried out is announced from the route."""

    @property
    def stream(self) -> GenerationStream: ...

    @property
    def activity(self) -> ThreadActivity: ...


async def announce(
    channels: Channels,
    session_id: uuid.UUID,
    thread_id: uuid.UUID | None,
    user_id: uuid.UUID,
    status: str,
    *,
    message_id: uuid.UUID | None = None,
    delivered_in: uuid.UUID | None = None,
) -> None:
    """Tell everyone watching how a session ended — its student on the session's own stream, and
    everyone who shares its thread on the thread's activity stream (`council_progress`).

    An answer `delivered_in` another thread than the one it was asked for in (§16.5.1) ends the
    session for both, and only the thread that holds it is told which message it is.

    After the commit that decided it, and never able to fail the session: a stream is a courtesy
    on top of rows that already say the same thing."""

    def progress(message: uuid.UUID | None) -> Event:
        return council_progress(
            session_id=str(session_id),
            status=status,
            message_id=str(message) if message is not None else None,
        )

    terminal: Event
    if status == "completed" and message_id is not None:
        terminal = done(message_id=str(message_id))
    elif status == "cancelled":
        terminal = stopped(message_id="", by=str(user_id))
    else:
        terminal = error(accounts_errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
    try:
        await channels.stream.publish(str(session_id), terminal)
        if thread_id is None:  # never started, so never shown in a thread (`_own_thread`)
            return
        if delivered_in not in (None, thread_id):
            await channels.activity.publish(str(delivered_in), progress(message_id))
            message_id = None
        await channels.activity.publish(str(thread_id), progress(message_id))
    except Exception:
        logger.warning(
            "A Council session's ending could not be announced; its row says it",
            exc_info=True,
            extra={"council_session_id": str(session_id)},
        )


@dataclass(slots=True)
class _Claimed:
    session_id: uuid.UUID
    token: uuid.UUID
    user_id: uuid.UUID
    thread_id: uuid.UUID
    question: str
    context: tuple[WireMessage, ...]
    language: Language
    effort: str
    subscription: Subscription
    reservation: Reservation
    lost: Sequence[ColumnElement[bool]]
    """Which of the session's ledger lines are for calls an earlier executor lost (`_lost`)."""

    skills: tuple[Skill, ...] = ()
    """The student's own choice, read back leniently."""

    applied: tuple[Skill, ...] | None = None
    """The skills an earlier executor settled on, or `None` if none has yet."""


async def _claim(session_id: uuid.UUID, c: RunCollaborators) -> _Claimed | Outcome:
    """Take the lease on a session, or say why there is nothing to do (see
    `deep_research._claim`, which this mirrors)."""
    now = datetime.now(UTC)
    ended: tuple[str, uuid.UUID | None, uuid.UUID] | None = None
    async with c.database.session() as session:
        row = await session.get(CouncilSession, session_id, with_for_update=True)
        if row is None or row.status not in (CouncilStatus.QUEUED, CouncilStatus.RUNNING):
            return Outcome("terminal")
        if runs.lease_is_live(row, now):
            assert row.lease_expires_at is not None
            return Outcome("leased", retry_after=(row.lease_expires_at - now).total_seconds() + 1)
        user = await session.get(User, row.user_id)
        if user is None or row.reservation_id is None:  # pragma: no cover — invariant
            return Outcome("terminal")
        subscription = await resolve_subscription(session, row.user_id)
        reservation = await reservation_for(session, row.reservation_id)
        if reservation is None:
            row.status = CouncilStatus.FAILED
            row.finished_at = now
            runs.surrender(row)
            ended = ("failed", row.thread_id, row.user_id)
        elif row.cancel_requested_at is not None or user.is_shut_out:
            await _close_cancelled(c.credits, session, row, subscription, at=now)
            ended = ("cancelled", row.thread_id, row.user_id)
        else:
            token = runs.grant(row, now, c.settings.agent_run_lease_seconds)
            row.status = CouncilStatus.RUNNING
            lost = _lost(row, now)
            await absorb_lines(session, reservation.id, *lost)
            asked_in = row.thread_id or await _own_thread(session, row)
            return _Claimed(
                session_id=row.id,
                token=token,
                user_id=row.user_id,
                thread_id=asked_in,
                question=row.question,
                context=tuple(message_from_json(item) for item in row.context or ()),
                language=user.preferred_language,
                effort=row.reasoning_effort,
                subscription=subscription,
                reservation=reservation,
                lost=lost,
                skills=skill_library.recall(row.skills),
                applied=(
                    skill_library.recall(row.applied_skills)
                    if row.applied_skills is not None
                    else None
                ),
            )
    assert ended is not None
    status, thread_id, user_id = ended
    await announce(c, session_id, thread_id, user_id, status)
    return Outcome(status)


def _lost(row: CouncilSession, claimed_at: datetime) -> list[ColumnElement[bool]]:
    """Which of a session's ledger lines are for calls made before it was claimed and not kept.
    Whoever claimed it makes them again, and a student pays for work once."""
    kept = (
        select(CouncilTake.id)
        .where(
            CouncilTake.session_id == row.id,
            CouncilTake.provider_request_id == LedgerLine.provider_request_id,
        )
        .exists()
    )
    lost = [LedgerLine.occurred_at <= claimed_at, ~kept]
    if row.applied_skills is not None:
        lost.append(LedgerLine.purpose != Purpose.SKILL_SELECTION.value)
    return lost


async def _own_thread(session: AsyncSession, row: CouncilSession) -> uuid.UUID:
    """A thread of the student's own for a session that names none, titled with its question
    (`chat.service.question_title`).

    A session still waiting or running when migration 0088 ran has none, and so has one the
    previous application version opened or completed since (expand-only, §30.4): that migration
    gave one, by the same rule, only to every completed session. The caller holds the row
    lock."""
    thread = Thread(
        user_id=row.user_id, title=chat_service.question_title(row.question), title_generated=True
    )
    session.add(thread)
    await session.flush()
    row.thread_id = thread.id
    return thread.id


async def _all[T](awaitables: Sequence[Coroutine[Any, Any, T]]) -> list[T]:
    """Run `awaitables` together, and if one fails cancel the rest and raise its error.

    `asyncio.gather` leaves the siblings of a failed call running, still calling the provider
    after the session has been released — their cost recorded nowhere. A task group cancels
    them, and its exception group is unwrapped to the failure that caused it.
    """
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(item) for item in awaitables]
    except BaseExceptionGroup as failed:
        raise failed.exceptions[0] from None
    return [task.result() for task in tasks]


_Step = tuple[CouncilTrailKind, dict[str, Any], int | None]
"""One trail step to write: its kind, its fields and its perspective."""


class _Execution:
    """One executor's work on one claimed Council session."""

    def __init__(self, c: RunCollaborators, claimed: _Claimed) -> None:
        self.c = c
        self.claimed = claimed
        self.panelists = c.settings.council_panelist_count
        self.prefix: tuple[WireMessage, ...] = (
            region_a(claimed.language),
            *claimed.context,
            WireMessage.user(claimed.question),
        )
        self.question_language = query_language(claimed.question, fallback=claimed.language.value)
        self.turn = MeteredTurn(
            client=c.client,
            structured=c.structured,
            admission=c.admission,
            metering=c.credits,
            database=c.database,
            subscription=claimed.subscription,
            reservation=claimed.reservation,
        )
        self.turn.enable_write_ahead()
        self.guard = runs.RunGuard(
            c.database,
            CouncilSession,
            claimed.session_id,
            claimed.token,
            running=CouncilStatus.RUNNING,
            lease_seconds=c.settings.agent_run_lease_seconds,
            heartbeat_seconds=c.settings.agent_run_heartbeat_seconds,
        )
        self.log = trail.StepLog(
            c.stream,
            claimed.session_id,
            failure="A Council session's trail could not be published; its rows say it",
            extra={"council_session_id": str(claimed.session_id)},
        )

    # ------------------------------------------------------------------------ running ---

    async def run(self, *, final_attempt: bool) -> Outcome:
        try:
            async with self.guard:
                # No action may outlive its hold (`admitted_work_ceiling`).
                deadline = asyncio.timeout(
                    self.c.credits.seconds_left(self.claimed.reservation, datetime.now(UTC))
                )
                try:
                    async with deadline:
                        answer = await self._deliberate()
                except TimeoutError:
                    if not deadline.expired():
                        raise
                    logger.warning(
                        "A Council session ran out of its hold's lifetime",
                        extra={"council_session_id": str(self.claimed.session_id)},
                    )
                    return await self._fail()
                return await self._complete(answer)
        except runs.LeaseLostError:
            return Outcome("lost")
        except StopRequestedError:
            if self.guard.lost:
                return Outcome("lost")
            return await self._cancel()
        except asyncio.CancelledError:
            await asyncio.shield(self._yield_lease())
            raise
        except CostCeilingReachedError:
            logger.warning(
                "A Council session no longer fits its student's 31-day ceiling",
                extra={"council_session_id": str(self.claimed.session_id)},
            )
            return await self._fail()
        except Exception:
            logger.exception(
                "Council session failed",
                extra={"council_session_id": str(self.claimed.session_id)},
            )
            if not final_attempt:
                await self._yield_lease()
                raise
            await self._fail()
            raise

    # ----------------------------------------------------------------- the deliberation ---

    async def _rows(self) -> dict[tuple[CouncilStage, int], str]:
        async with self.c.database.session() as session:
            found = await session.execute(
                select(CouncilTake).where(CouncilTake.session_id == self.claimed.session_id)
            )
            return {(row.stage, row.position): row.content for row in found.scalars().all()}

    async def _store(
        self,
        stage: CouncilStage,
        position: int,
        label: str | None,
        text: str,
        provider_request_id: str | None,
    ) -> None:
        """Keep one finished call, and the trail step that shows it, in one transaction fenced by
        the lease. A conflict means an earlier executor already kept it — and showed it.

        A take or review is kept without its closing sentence for the student
        (`council_trail.split_conclusion`), which goes on its trail step alone, where it may be
        shown. `provider_request_id` is the provider's own id for the call — the identifier the
        ledger's cost row carries for it (`ModelCall.provider_request_id`) — so a take can be
        traced to what it cost; a locally minted id would name no call at all."""
        content, said = (
            (text, "") if stage is CouncilStage.SYNTHESIS else council_trail.split_conclusion(text)
        )
        async with self.log.ordered():
            events: list[Event] = []
            async with self.c.database.session() as session:
                row = await self._lock(session)
                kept = await session.scalar(
                    insert(CouncilTake)
                    .values(
                        id=uuid.uuid4(),
                        session_id=self.claimed.session_id,
                        stage=stage,
                        position=position,
                        agent_role=label,
                        content=content,
                        provider_request_id=provider_request_id,
                    )
                    .on_conflict_do_nothing(constraint="uq_council_takes_session_id_stage_position")
                    .returning(CouncilTake.id)
                )
                if kept is not None and stage is not CouncilStage.SYNTHESIS:
                    sentence = shown_sentence(said, language=self.question_language)
                    kind, field = (
                        (CouncilTrailKind.TAKE, "conclusion")
                        if stage is CouncilStage.TAKE
                        else (CouncilTrailKind.REVIEW, "note")
                    )
                    events = await self._steps(session, row, [(kind, {field: sentence}, position)])
            await self.log.publish(events)

    async def _once(self, kind: CouncilTrailKind, data: dict[str, Any]) -> None:
        """A step the trail holds once a session — `convened`, `writing` — written under the row
        lock unless an earlier executor already wrote it."""
        async with self.log.ordered():
            events: list[Event] = []
            async with self.c.database.session() as session:
                row = await self._lock(session)
                if not await council_trail.written(session, row.id, kind):
                    events = await self._steps(session, row, [(kind, data, None)])
            await self.log.publish(events)

    async def _steps(
        self, session: AsyncSession, row: CouncilSession, steps: Sequence[_Step]
    ) -> list[Event]:
        """Add `steps` to the session's trail in the caller's transaction, and return their
        events for after it commits."""
        items = [
            council_trail.step(row, kind, data, perspective=perspective)
            for kind, data, perspective in steps
        ]
        session.add_all(items)
        await session.flush()
        return [
            council_trail_event(described.model_dump(mode="json"))
            for item in items
            if (described := council_trail.describe(item)) is not None
        ]

    async def _settle_skills(self) -> None:
        """Decide the skills the whole deliberation follows, once, and fold them into the
        question every call rereads (§15.6).

        A resumed session reads back what its first executor settled on, so its remaining calls
        follow the skills its first takes followed and the selection is paid for once. Settled
        before any take, because every take, review and the synthesis share one prefix: a skill
        added later would leave half a deliberation in one style.
        """
        applied = self.claimed.applied
        if applied is None:
            selection = _selection(
                self.claimed.skills,
                self.claimed.language,
                self.claimed.question,
                self.claimed.context,
                self.c.credits,
                self.c.client,
            )
            if selection.request is not None:
                await self.guard.check()
            applied = await selection.applied(self.turn)
            await self.turn.persist()
            async with self.c.database.session() as session:
                row = await self._lock(session)
                row.applied_skills = skill_library.identifiers(applied)
            self.claimed.applied = applied
        self.prefix = (
            region_a(self.claimed.language),
            *self.claimed.context,
            WireMessage.user(skill_library.fold(applied, self.claimed.question)),
        )

    async def _deliberate(self) -> str:
        """The takes, the reviews and the synthesis — each read back where an earlier executor
        already kept it — and the answer they came to."""
        effort = self.claimed.effort
        await self._once(
            CouncilTrailKind.CONVENED,
            {
                "perspectives": [
                    {"id": str(index), "label": _panelist_label(index)}
                    for index in range(self.panelists)
                ]
            },
        )
        await self._settle_skills()
        done_rows = await self._rows()

        owed = [i for i in range(self.panelists) if (CouncilStage.TAKE, i) not in done_rows]
        await _all([self._take(index, effort) for index in owed])
        done_rows = await self._rows()
        takes = [done_rows[(CouncilStage.TAKE, i)] for i in range(self.panelists)]

        owed = [i for i in range(self.panelists) if (CouncilStage.REVIEW, i) not in done_rows]
        await _all([self._review(index, effort, takes) for index in owed])
        done_rows = await self._rows()
        reviews = [done_rows[(CouncilStage.REVIEW, i)] for i in range(self.panelists)]

        if (CouncilStage.SYNTHESIS, 0) not in done_rows:
            await self.guard.check()
            await self._once(CouncilTrailKind.WRITING, {})
            await self._synthesise(effort, takes, reviews)
            done_rows = await self._rows()
        return done_rows[(CouncilStage.SYNTHESIS, 0)]

    async def _written(self, request: InferenceRequest) -> tuple[str, str | None]:
        """What one call of the deliberation wrote, and the provider's id for it.

        Chinese characters the call was not given are written again before the text is kept
        (`script_guard.Guard`, §32.154), so a slip reaches neither the trail, the calls that read
        this one, nor the answer. The rewriting call is the session's own, under the stage's
        purpose."""
        completion = await self.turn.complete(request)
        guard = script_guard.Guard(
            script_guard.shown(request.messages),
            request.purpose,
            self.turn.complete,
            self.turn.levels,
            person=self.claimed.question,
        )
        return await guard.text(answer_of(completion)), completion.provider_request_id

    async def _take(self, index: int, effort: str) -> None:
        """One independent panelist's first-pass answer (§13.2 step 2, §13.3)."""
        await self.guard.check()
        text, provider_request_id = await self._written(
            InferenceRequest(
                messages=(*self.prefix, WireMessage.user(take_message(index))),
                purpose=Purpose.COUNCIL_TAKE,
                effort=effort,
            )
        )
        await self._store(
            CouncilStage.TAKE, index, _panelist_label(index), text, provider_request_id
        )

    async def _review(self, index: int, effort: str, takes: list[str]) -> None:
        """One panelist reviewing every *other* take (§13.2 step 3)."""
        await self.guard.check()
        others = "\n\n".join(
            f"Take {position + 1}: {content}"
            for position, content in enumerate(takes)
            if position != index
        )
        text, provider_request_id = await self._written(
            InferenceRequest(
                messages=(*self.prefix, WireMessage.user(review_message(others))),
                purpose=Purpose.COUNCIL_REVIEW,
                effort=effort,
            )
        )
        await self._store(
            CouncilStage.REVIEW, index, _panelist_label(index), text, provider_request_id
        )

    async def _synthesise(self, effort: str, takes: list[str], reviews: list[str]) -> None:
        """§13.2 step 4: one final pass, in Eulen's own voice. Kept, and never streamed until the
        session's ending has delivered it (`_complete`)."""
        deliberation = "\n\n".join(
            (
                "\n\n".join(f"Take: {content}" for content in takes),
                "\n\n".join(f"Review: {content}" for content in reviews),
            )
        )
        text, provider_request_id = await self._written(
            InferenceRequest(
                messages=(
                    *self.prefix,
                    WireMessage.user(SYNTHESIS_INSTRUCTION.format(deliberation=deliberation)),
                ),
                purpose=Purpose.COUNCIL_SYNTHESIS,
                effort=effort,
            )
        )
        await self._store(CouncilStage.SYNTHESIS, 0, None, text, provider_request_id)

    # ------------------------------------------------------------------------ endings ---

    async def _lock(self, session: AsyncSession) -> CouncilSession:
        row = await session.get(CouncilSession, self.claimed.session_id, with_for_update=True)
        if (
            row is None
            or row.status is not CouncilStatus.RUNNING
            or not runs.holds(row, self.claimed.token)
        ):
            raise runs.LeaseLostError
        return row

    async def _lock_to_charge(self, session: AsyncSession) -> CouncilSession:
        """The session, for an ending its student pays for. A call an earlier executor still had
        out when this one took over may have been filed since, and is Eulen's too."""
        row = await self._lock(session)
        await absorb_lines(session, self.turn.reservation.id, *self.claimed.lost)
        return row

    async def _complete(self, answer: str) -> Outcome:
        """Deliver the answer into the thread, complete the session and settle its hold: one
        transaction, unless the student cancelled — read under the row lock the cancel route
        writes it under, so an answer is never delivered after a Cancel was honoured.

        The answer lands where a Deep Research report would (`chat.service.deliver`): the thread
        it was asked in, or — where its student can no longer read that thread — their own copy
        of it (§16.5.1). Only then does it stream, as `delta`s ahead of `done`."""
        now = datetime.now(UTC)
        notice: Notification | None = None
        message_id: uuid.UUID | None = None
        delivered_in: uuid.UUID | None = None
        async with self.c.database.session() as session:
            row = await self._lock_to_charge(session)
            if row.cancel_requested_at is not None:
                await _close_cancelled(
                    self.c.credits, session, row, self.claimed.subscription, at=now, turn=self.turn
                )
            else:
                message = await chat_service.deliver(
                    session,
                    self.claimed.thread_id,
                    author=row.user_id,
                    content=answer,
                    title=row.question,
                    skills=skill_library.identifiers(self.claimed.applied or ()),
                )
                row.status = CouncilStatus.COMPLETED
                row.message_id = message.id
                row.finished_at = now
                runs.surrender(row)
                await self.c.credits.settle(
                    session,
                    self.claimed.subscription,
                    reservation=self.turn.reservation,
                    calls=self.turn.recorded,
                    resolved=self.turn.resolved,
                    unresolved=self.turn.unresolved,
                    at=now,
                )
                message_id, delivered_in = message.id, message.thread_id
                notice = await self.c.notifier.record_for(
                    session,
                    self.claimed.user_id,
                    category=NotificationCategory.COUNCIL_READY,
                    payload={
                        "council_session_id": str(self.claimed.session_id),
                        "message_id": str(message.id),
                    },
                )
        status = "completed" if message_id is not None else "cancelled"
        if message_id is not None:
            await trail.stream_delivered(
                self.c.stream,
                self.claimed.session_id,
                answer,
                failure="A Council answer could not be streamed; its message holds it",
                extra={"council_session_id": str(self.claimed.session_id)},
            )
        await self._announce(status, message_id, delivered_in)
        if notice is not None:
            try:
                await self.c.notifier.deliver(notice, at=now)
            except Exception:
                logger.warning(
                    "Council notification delivery failed; its durable row stands",
                    exc_info=True,
                    extra={"council_session_id": str(self.claimed.session_id)},
                )
        return Outcome(status)

    async def _cancel(self) -> Outcome:
        now = datetime.now(UTC)
        async with self.c.database.session() as session:
            row = await self._lock_to_charge(session)
            await _close_cancelled(
                self.c.credits, session, row, self.claimed.subscription, at=now, turn=self.turn
            )
        await self._announce("cancelled", None)
        return Outcome("cancelled")

    async def _fail(self) -> Outcome:
        """Failed on Eulen's or the provider's side: nothing is charged, and what the session
        had cost is recorded as Eulen's (§20.5)."""
        now = datetime.now(UTC)
        try:
            async with self.c.database.session() as session:
                row = await self._lock(session)
                row.status = CouncilStatus.FAILED
                row.finished_at = now
                runs.surrender(row)
                await self.c.credits.release(
                    session,
                    self.claimed.subscription,
                    reservation=self.turn.reservation,
                    calls=self.turn.recorded,
                    resolved=self.turn.resolved,
                    unresolved=self.turn.unresolved,
                    at=now,
                )
        except runs.LeaseLostError:
            return Outcome("lost")
        await self._announce("failed", None)
        return Outcome("failed")

    async def _announce(
        self,
        status: str,
        message_id: uuid.UUID | None,
        delivered_in: uuid.UUID | None = None,
    ) -> None:
        await announce(
            self.c,
            self.claimed.session_id,
            self.claimed.thread_id,
            self.claimed.user_id,
            status,
            message_id=message_id,
            delivered_in=delivered_in,
        )

    async def _yield_lease(self) -> None:
        """Hand the session back, with what its calls cost (`deep_research._yield_lease`)."""
        try:
            await self.turn.persist()
            async with self.c.database.session() as session:
                row = await session.get(
                    CouncilSession, self.claimed.session_id, with_for_update=True
                )
                if row is not None and runs.holds(row, self.claimed.token):
                    runs.surrender(row)
        except Exception:
            logger.warning(
                "A Council session's lease could not be handed back; it lapses by itself",
                exc_info=True,
                extra={"council_session_id": str(self.claimed.session_id)},
            )


async def _deliver_one(database: Database, channels: Channels, session_id: uuid.UUID) -> bool:
    """`deliver_undelivered`'s work on one session; whether it delivered."""
    async with database.session() as session:
        row = await session.get(CouncilSession, session_id, with_for_update=True)
        if row is None or row.status is not CouncilStatus.COMPLETED or row.message_id:
            return False
        answer = await session.scalar(
            select(CouncilTake.content).where(
                CouncilTake.session_id == session_id,
                CouncilTake.stage == CouncilStage.SYNTHESIS,
            )
        )
        if answer is None:
            return False
        asked_in = row.thread_id or await _own_thread(session, row)
        message = await chat_service.deliver(
            session,
            asked_in,
            author=row.user_id,
            content=answer,
            title=row.question,
            skills=skill_library.identifiers(
                skill_library.recall(
                    row.applied_skills if row.applied_skills is not None else row.skills
                )
            ),
        )
        row.message_id = message.id
        notices = await session.execute(
            select(Notification).where(
                Notification.user_id == row.user_id,
                Notification.category == NotificationCategory.COUNCIL_READY,
                Notification.payload["council_session_id"].astext == str(session_id),
            )
        )
        for notice in notices.scalars().all():
            notice.payload = {**notice.payload, "message_id": str(message.id)}
        user_id, message_id, delivered_in = row.user_id, message.id, message.thread_id
    logger.warning(
        "A Council answer the previous release completed was delivered into its thread",
        extra={"council_session_id": str(session_id)},
    )
    await announce(
        channels,
        session_id,
        asked_in,
        user_id,
        "completed",
        message_id=message_id,
        delivered_in=delivered_in,
    )
    return True


async def deliver_undelivered(database: Database, channels: Channels) -> int:
    """Deliver into Chat each answer the previous release completed without delivering, once,
    and return how many were (migration 0088 is expand-only, §30.4).

    That release's worker can still finish a session after the migration ran: it stores the
    synthesis, completes the session and raises its notice, and knows nothing of a thread. Each
    such session — completed, its synthesis stored, no message — is delivered here as `_complete`
    would have: under its row lock, re-read so two sweeps deliver it once; into its thread, or a
    thread of its student's own where it has none (`_own_thread`); with its notice given the
    message, so it leads there; and announced to the thread after the commit. Its settlement was
    that release's, and is not touched. Called by the recovery sweep (`recovery`)."""
    async with database.session() as session:
        found = await session.execute(
            select(CouncilSession.id).where(
                CouncilSession.status == CouncilStatus.COMPLETED,
                CouncilSession.message_id.is_(None),
                select(CouncilTake.id)
                .where(
                    CouncilTake.session_id == CouncilSession.id,
                    CouncilTake.stage == CouncilStage.SYNTHESIS,
                )
                .exists(),
            )
        )
        waiting = list(found.scalars().all())
    delivered = 0
    for session_id in waiting:
        try:
            done_here = await _deliver_one(database, channels, session_id)
        except Exception:
            # One answer that cannot be delivered now is left for the next sweep, never in the
            # way of the others.
            logger.warning(
                "A completed Council answer could not be delivered; the next sweep tries again",
                exc_info=True,
                extra={"council_session_id": str(session_id)},
            )
            continue
        delivered += done_here
    return delivered


async def execute(
    session_id: uuid.UUID, collaborators: RunCollaborators, *, final_attempt: bool = True
) -> Outcome:
    """The worker job body: takes, reviews, synthesis, and the one transaction that ends the
    session — delivering its answer into the thread when it completes.

    Idempotent against a redelivery (§24.3) and resumable from the calls already stored; see
    `deep_research.execute` for the contract, which this shares.
    """
    claimed = await _claim(session_id, collaborators)
    if isinstance(claimed, Outcome):
        return claimed
    return await _Execution(collaborators, claimed).run(final_attempt=final_attempt)


__all__ = [
    "CONCLUSION_INSTRUCTION",
    "INSTRUCTION_ECHOES",
    "PANELIST_LABELS",
    "PANELIST_ROLES",
    "REVIEW_INSTRUCTION_TEMPLATE",
    "REVIEW_NOTE_INSTRUCTION",
    "SYNTHESIS_INSTRUCTION",
    "Channels",
    "RunCollaborators",
    "announce",
    "deliver_undelivered",
    "execute",
    "opening_hold",
    "request_cancel",
    "review_message",
    "shown_sentence",
    "start",
    "take_message",
]
