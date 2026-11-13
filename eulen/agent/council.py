"""Council — independent takes, cross-review, first-person synthesis (§13).

## Model Experience

**Model-visible text:** the shared question, replayed unchanged for every stage, behind the
instructions of the skills the session follows (`services.skills.fold`); one trailing role
message per panelist at the take stage (`PANELIST_ROLES`); each other panelist's take, at the
review stage; and `SYNTHESIS_INSTRUCTION` at the last. Before the first take, where the student
left a skill category free, one selection call (`services.skills.selection_request`).

**Token effect:** the most token-hungry surface in the product (§13.3) —
`council_panelist_count` independent takes, the same number of cross-reviews, and one
synthesis pass, all at the student's own Council reasoning setting (§13.4). Charged exactly
what those calls cost at catalogued prices (§18.6), like every other action. Each skill the session
follows adds its body (468 to 550 tokens) to the shared question every call rereads, and the
selection call, at the internal level, is region A, the question and 276 tokens of menu.

**KV cache effect:** this is §32.32's whole point. **Panelists differ by a trailing
role message, never by system prompt** — every take request replays the identical
`(region A, region C where the session carries one, question)` prefix and appends one
different final message, so N-1 of the N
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

## Durable, resumable, cancellable, and settled once

The same machinery as Deep Research (`runs.py`; see `deep_research.py`): one executor at a
time under a fenced lease; every call written to the ledger as it completes; the ending —
completed, cancelled or failed — one transaction that settles or releases the hold.

**Each take and each review is stored the moment it completes**, under its stage and
position, so a session that is interrupted resumes owing only the calls it has not made: the
takes that finished are read back, not asked again, and the review stage starts from them. The
stored `reasoning_effort` is the setting the hold was sized for and the setting every call runs
at, whatever the student's dial says by the time the session starts. When one call of a
concurrent stage fails, its siblings are cancelled rather than left running unrecorded.

**Each stage's completion is announced as it happens**, on §7.5's per-student channel — the one
stream §7.5 names for Council progress — so a deliberation is watched unfolding rather than
polled (§13.2's "visibly shown", `EULEN_UX_BLUEPRINT.md` §4.7). The event carries the stage and
the session; the deliberation itself is read where it already is, `GET /v1/council/sessions/{id}`.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors as accounts_errors
from eulen.accounts.credits import CreditService, Recorded, refusal_error
from eulen.accounts.ledger import Purpose, Reservation, lock_account, reservation_for
from eulen.accounts.metering import Action
from eulen.accounts.models import Language, User
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import context as agent_context
from eulen.agent import runs
from eulen.agent.checkpoint import message_from_json, message_to_json
from eulen.agent.models import CouncilSession, CouncilStage, CouncilStatus, CouncilTake
from eulen.agent.runs import Outcome
from eulen.agent.toolloop import StopRequestedError
from eulen.chat.streaming import (
    GenerationStream,
    NotificationStream,
    council_stage,
    done,
    error,
    stopped,
)
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController
from eulen.inference.client import InferenceClient, InferenceRequest, answer_of
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.metered import predicted_cost, request_prediction
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import effort_for
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import count_messages
from eulen.inference.wire import Message as WireMessage
from eulen.inference.wire import serialise
from eulen.services import skills as skill_library
from eulen.services.models import Notification, NotificationCategory
from eulen.services.notifications import Notifier
from eulen.services.skills import Skill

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

    **From whole sessions where they were measured**, the 95th percentile of what they cost. A
    question or a grounding conversation longer than the measured ones adds what every call
    rereads. Refunded down to what the session cost, and what a call can cost at worst is checked
    as it leaves.

    A level no session was measured at is built call by call: takes read the shared prefix and
    one role, each review the prefix and every other take, the synthesis the prefix and every
    take and review, each at the size such calls have measurably been.
    """
    panelists = metering.settings.council_panelist_count
    selection = (
        request_prediction(
            metering, client, _selection(language, question, context, metering, client), at
        )
        if skill_library.selectable(skills)
        else Decimal(0)
    )
    held_question = skill_library.fold(skill_library.worst_case(skills), question)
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
        take_prompt = (*prefix, WireMessage.user(_panelist_role(0)))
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
                messages=(*prefix, WireMessage.user(_panelist_role(index))),
                purpose=Purpose.COUNCIL_TAKE,
                effort=take_effort,
            ),
            at,
        )
    review_prompt = (*prefix, WireMessage.user(REVIEW_INSTRUCTION_TEMPLATE.format(others="")))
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


def _selection(
    language: Language,
    question: str,
    context: Sequence[WireMessage],
    metering: CreditService,
    client: InferenceClient,
) -> InferenceRequest:
    """The session's skill selection: region A, its conversation, its question (§15.6)."""
    return skill_library.selection_request(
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
    question: str,
    credit_service: CreditService,
    client: InferenceClient,
    now: datetime | None = None,
    thread_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
    skills: Sequence[Skill] = (),
) -> CouncilSession:
    """Reserve and open one Council session (§13.2, §18.5).

    `skills` are the student's own choice, already checked (§15.6); stored on the session, and
    joined by Eulen's own pick for any category left free when the session first runs.

    Max-exclusivity and the general-pool admission are both enforced by
    `credit_service.reserve` refusing before any reservation is taken — the same
    "refuses before the block is entered" property `MeteredInference.turn` documents,
    reused manually here for the reason `deep_research.py`'s own docstring gives:
    settlement, not release, is what a run's real cost needs.

    Where `thread_id` is given, the thread's recent messages travel with the question as region C
    (§13.2, founder 2026-10-13) — the same context Deep Research carries, under the same
    boundaries (`eulen/agent/context.py`). They are read once, here, sized into the hold and kept
    on the session (`council_sessions.context`), so the calls send exactly what was held for.
    The caller has already proved the student may read that thread. Council itself stays a
    top-level surface: the thread is where its question came from, not where its answer goes.

    **A retried request with the same `idempotency_key` is the same session** (§26.3): the
    existing session is returned before any hold is taken, so a double-click convenes one
    Council and holds one reservation, not two.
    """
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
    context: tuple[WireMessage, ...] = ()
    if thread_id is not None:
        context = await agent_context.conversation(
            session, thread_id, limit=credit_service.settings.agent_context_max_messages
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
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    council_session = CouncilSession(
        user_id=user.id,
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
    reservation: Reservation | None = None,
    recorded: Sequence[Recorded] = (),
) -> None:
    """Finish a session as cancelled, settling what it did. The caller holds the row lock."""
    council_session.status = CouncilStatus.CANCELLED
    council_session.finished_at = at
    runs.surrender(council_session)
    await runs.settle_or_release(
        metering,
        session,
        council_session,
        subscription,
        at=at,
        reservation=reservation,
        recorded=recorded,
    )


@dataclass(slots=True)
class _Claimed:
    session_id: uuid.UUID
    token: uuid.UUID
    user_id: uuid.UUID
    question: str
    context: tuple[WireMessage, ...]
    language: Language
    effort: str
    subscription: Subscription
    reservation: Reservation
    skills: tuple[Skill, ...] = ()
    """The student's own choice, read back leniently."""

    applied: tuple[Skill, ...] | None = None
    """The skills an earlier executor settled on, or `None` if none has yet."""


async def _claim(session_id: uuid.UUID, c: RunCollaborators) -> _Claimed | Outcome:
    """Take the lease on a session, or say why there is nothing to do (see
    `deep_research._claim`, which this mirrors)."""
    now = datetime.now(UTC)
    ended: tuple[str, uuid.UUID] | None = None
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
            ended = ("failed", row.user_id)
        elif row.cancel_requested_at is not None:
            await _close_cancelled(
                c.credits, session, row, subscription, at=now, reservation=reservation
            )
            ended = ("cancelled", row.user_id)
        else:
            token = runs.grant(row, now, c.settings.agent_run_lease_seconds)
            row.status = CouncilStatus.RUNNING
            return _Claimed(
                session_id=row.id,
                token=token,
                user_id=row.user_id,
                question=row.question,
                context=tuple(message_from_json(item) for item in row.context or ()),
                language=user.preferred_language,
                effort=row.reasoning_effort,
                subscription=subscription,
                reservation=reservation,
                skills=skill_library.recall(row.skills),
                applied=(
                    skill_library.recall(row.applied_skills)
                    if row.applied_skills is not None
                    else None
                ),
            )
    assert ended is not None
    status, user_id = ended
    await _announce(c, session_id, user_id, status)
    return Outcome(status)


async def _announce(
    c: RunCollaborators, session_id: uuid.UUID, user_id: uuid.UUID, status: str
) -> None:
    """The session's ending on its own stream. After the commit that decided it, and never able
    to fail the run."""
    if status == "completed":
        event = done(message_id=str(session_id))
    elif status == "cancelled":
        event = stopped(message_id="", by=str(user_id))
    else:
        event = error(accounts_errors.ErrorCode.PROVIDER_UNAVAILABLE.value)
    try:
        await c.stream.publish(str(session_id), event)
    except Exception:
        logger.warning(
            "A Council session's ending could not be announced; its row says it",
            exc_info=True,
            extra={"council_session_id": str(session_id)},
        )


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
                        await self._deliberate()
                except TimeoutError:
                    if not deadline.expired():
                        raise
                    logger.warning(
                        "A Council session ran out of its hold's lifetime",
                        extra={"council_session_id": str(self.claimed.session_id)},
                    )
                    return await self._fail()
                return await self._complete()
        except runs.LeaseLostError:
            return Outcome("lost")
        except StopRequestedError:
            if self.guard.lost:
                return Outcome("lost")
            return await self._cancel()
        except asyncio.CancelledError:
            await asyncio.shield(self._yield_lease())
            raise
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
        content: str,
        provider_request_id: str | None,
    ) -> None:
        """Keep one finished call. A conflict means an earlier executor already did.

        `provider_request_id` is the provider's own id for the call — the identifier the
        ledger's cost row carries for it (`ModelCall.provider_request_id`) — so a take can be
        traced to what it cost; a locally minted id would name no call at all."""
        async with self.c.database.session() as session:
            await session.execute(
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
            )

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
            picked: tuple[Skill, ...] = ()
            if skill_library.selectable(self.claimed.skills):
                await self.guard.check()
                picked = await skill_library.select(
                    self.turn,
                    _selection(
                        self.claimed.language,
                        self.claimed.question,
                        self.claimed.context,
                        self.c.credits,
                        self.c.client,
                    ),
                )
            applied = skill_library.combine(self.claimed.skills, skill_library.identifiers(picked))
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

    async def _deliberate(self) -> None:
        effort = self.claimed.effort
        await self._settle_skills()
        done_rows = await self._rows()

        owed = [i for i in range(self.panelists) if (CouncilStage.TAKE, i) not in done_rows]
        await _all([self._take(index, effort) for index in owed])
        done_rows = await self._rows()
        takes = [done_rows[(CouncilStage.TAKE, i)] for i in range(self.panelists)]
        await self._stage_finished(CouncilStage.TAKE)

        owed = [i for i in range(self.panelists) if (CouncilStage.REVIEW, i) not in done_rows]
        await _all([self._review(index, effort, takes) for index in owed])
        done_rows = await self._rows()
        reviews = [done_rows[(CouncilStage.REVIEW, i)] for i in range(self.panelists)]
        await self._stage_finished(CouncilStage.REVIEW)

        if (CouncilStage.SYNTHESIS, 0) not in done_rows:
            await self._synthesise(effort, takes, reviews)
        await self._stage_finished(CouncilStage.SYNTHESIS)

    async def _stage_finished(self, stage: CouncilStage) -> None:
        """Announce one finished stage on the student's own channel (§7.5, §13.2).

        After the stage's rows are stored, never before: a client told a stage is in can read all
        of it, which is what makes the event worth having. Published on every attempt that reaches
        the boundary, a resumed one included — the previous attempt may have died between storing
        a stage and announcing it, and a stage that is genuinely finished is still finished
        however many times that is said.

        Never able to fail the session, for the reason `_announce` gives: an unreachable Redis
        costs the student a progress event, not their deliberation.
        """
        try:
            await self.c.notifications.publish(
                str(self.claimed.user_id),
                council_stage(session_id=str(self.claimed.session_id), stage=stage.value),
            )
        except Exception:
            logger.warning(
                "A Council stage's completion could not be announced",
                exc_info=True,
                extra={"council_session_id": str(self.claimed.session_id)},
            )

    async def _take(self, index: int, effort: str) -> None:
        """One independent panelist's first-pass answer (§13.2 step 2, §13.3)."""
        await self.guard.check()
        role = _panelist_role(index)
        completion = await self.turn.complete(
            InferenceRequest(
                messages=(*self.prefix, WireMessage.user(role)),
                purpose=Purpose.COUNCIL_TAKE,
                effort=effort,
            )
        )
        await self._store(
            CouncilStage.TAKE,
            index,
            _panelist_label(index),
            answer_of(completion),
            completion.provider_request_id,
        )

    async def _review(self, index: int, effort: str, takes: list[str]) -> None:
        """One panelist reviewing every *other* take (§13.2 step 3)."""
        await self.guard.check()
        others = "\n\n".join(
            f"Take {position + 1}: {content}"
            for position, content in enumerate(takes)
            if position != index
        )
        completion = await self.turn.complete(
            InferenceRequest(
                messages=(
                    *self.prefix,
                    WireMessage.user(REVIEW_INSTRUCTION_TEMPLATE.format(others=others)),
                ),
                purpose=Purpose.COUNCIL_REVIEW,
                effort=effort,
            )
        )
        await self._store(
            CouncilStage.REVIEW,
            index,
            _panelist_label(index),
            answer_of(completion),
            completion.provider_request_id,
        )

    async def _synthesise(self, effort: str, takes: list[str], reviews: list[str]) -> None:
        """§13.2 step 4: one final pass, in Eulen's own voice."""
        await self.guard.check()
        deliberation = "\n\n".join(
            (
                "\n\n".join(f"Take: {content}" for content in takes),
                "\n\n".join(f"Review: {content}" for content in reviews),
            )
        )
        completion = await self.turn.complete(
            InferenceRequest(
                messages=(
                    *self.prefix,
                    WireMessage.user(SYNTHESIS_INSTRUCTION.format(deliberation=deliberation)),
                ),
                purpose=Purpose.COUNCIL_SYNTHESIS,
                effort=effort,
            )
        )
        await self._store(
            CouncilStage.SYNTHESIS,
            0,
            None,
            answer_of(completion),
            completion.provider_request_id,
        )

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

    async def _complete(self) -> Outcome:
        """Complete the session and settle its hold in one transaction, unless the student
        cancelled — read under the row lock the cancel route writes it under."""
        now = datetime.now(UTC)
        notice: Notification | None = None
        async with self.c.database.session() as session:
            row = await self._lock(session)
            if row.cancel_requested_at is not None:
                await _close_cancelled(
                    self.c.credits,
                    session,
                    row,
                    self.claimed.subscription,
                    at=now,
                    reservation=self.turn.reservation,
                    recorded=self.turn.recorded,
                )
                status = "cancelled"
            else:
                row.status = CouncilStatus.COMPLETED
                row.finished_at = now
                runs.surrender(row)
                await self.c.credits.settle(
                    session,
                    self.claimed.subscription,
                    reservation=self.turn.reservation,
                    calls=self.turn.recorded,
                    unresolved=self.turn.unresolved,
                    at=now,
                )
                status = "completed"
                notice = await self.c.notifier.record_for(
                    session,
                    self.claimed.user_id,
                    category=NotificationCategory.COUNCIL_READY,
                    payload={"council_session_id": str(self.claimed.session_id)},
                )
        await _announce(self.c, self.claimed.session_id, self.claimed.user_id, status)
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
            row = await self._lock(session)
            await _close_cancelled(
                self.c.credits,
                session,
                row,
                self.claimed.subscription,
                at=now,
                reservation=self.turn.reservation,
                recorded=self.turn.recorded,
            )
        await _announce(self.c, self.claimed.session_id, self.claimed.user_id, "cancelled")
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
                    unresolved=self.turn.unresolved,
                    at=now,
                )
        except runs.LeaseLostError:
            return Outcome("lost")
        await _announce(self.c, self.claimed.session_id, self.claimed.user_id, "failed")
        return Outcome("failed")

    async def _yield_lease(self) -> None:
        try:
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


async def execute(
    session_id: uuid.UUID, collaborators: RunCollaborators, *, final_attempt: bool = True
) -> Outcome:
    """The worker job body: takes, reviews, synthesis, and the one transaction that ends it.

    Idempotent against a redelivery (§24.3) and resumable from the calls already stored; see
    `deep_research.execute` for the contract, which this shares.
    """
    claimed = await _claim(session_id, collaborators)
    if isinstance(claimed, Outcome):
        return claimed
    return await _Execution(collaborators, claimed).run(final_attempt=final_attempt)


__all__ = [
    "PANELIST_LABELS",
    "PANELIST_ROLES",
    "REVIEW_INSTRUCTION_TEMPLATE",
    "SYNTHESIS_INSTRUCTION",
    "RunCollaborators",
    "execute",
    "opening_hold",
    "request_cancel",
    "start",
]
