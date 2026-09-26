"""Running a turn, and what happens after the answer: memory extraction, titling, and
embedding (§7.9, §11.3, §11.4, §18.3, §24.3).

`run_turn` is the interactive worker's one job: it runs a started turn to its end
(`chat/conductor.py::execute`). `sweep_stalled_turns` is the scheduled repair for a turn
whose worker died. Everything below them follows an answer.

**Never blocking the response** (§11.3). Every job here runs after the turn has streamed,
and a failure costs a fact or a thread's name rather than a student their answer. That is
the whole reason these are jobs rather than steps in the turn.

**Every job is idempotent, because §24.3 assumes at-least-once execution.** Memory
extraction claims its turn with a conditional `UPDATE` (§11.3); titling checks
`title_generated` before writing; embedding computes the same vector whichever run does
it.

**Auxiliary calls are attributed to the turn that triggered them, and debit nothing**
(§9.4 rule 2, §18.3, §18.9). They run through `MeteredInference.attributed`, which takes
§20.2's admission and records to §25.2's per-call stream against the turn's own
`reservation_id` — because `w_aux` already charged for this work when the turn was
admitted, and charging again would bill a student twice for one thing.
**[DECIDED — founder, 2026-08-26]**
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import Purpose, TurnDimensions
from eulen.accounts.metering import MESSAGE_ACTION
from eulen.accounts.models import ReasoningTemperature, User
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import conductor, service, titles
from eulen.chat.models import Generation, MessageRole, Thread
from eulen.chat.models import Message as MessageRow
from eulen.chat.runtime import ChatRuntime
from eulen.chat.turn import wire_history
from eulen.inference.client import InferenceError, InferenceRequest
from eulen.inference.reasoning import effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.memory import lifecycle
from eulen.memory import service as memory_service
from eulen.memory.models import UserMemory

logger = logging.getLogger(__name__)

STATE_KEY = "chat"
"""Where the worker's context carries the runtime these jobs need."""


def _runtime(ctx: dict[str, Any]) -> ChatRuntime:
    runtime = ctx[STATE_KEY]
    if not isinstance(runtime, ChatRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError("The worker context carries no chat runtime.")
    return runtime


async def run_turn(ctx: dict[str, Any], generation_id: str) -> str:
    """Run one started turn to its end (§7.9). Idempotent: a redelivered job for a turn
    already running, or already closed, finds nothing to claim."""
    return await conductor.execute(_runtime(ctx), uuid.UUID(generation_id))


async def sweep_stalled_turns(ctx: dict[str, Any]) -> int:
    """Repair what dead workers left stuck, and schedule the next repair (§7.9, §24.4)."""
    return await conductor.sweep_and_reschedule(_runtime(ctx), datetime.now(UTC))


def _dimensions(path: Sequence[MessageRow], language: str | None) -> TurnDimensions:
    """How this job's calls are labelled in §25.2's stream (§25.3).

    Depth is the student's own messages on the active path -- the same derivation
    `TurnRunner.prepare` uses, and for the same reasons: `system_note` rows are not turns,
    and a branch makes the path shorter than the thread. No `+ 1` here, unlike there,
    because a post-turn job runs *after* its turn's message is on the path.

    `passage_count` is deliberately left null. It is a fact about the turn rather than the
    call, and only the turn knows it -- these jobs never ground. The turn's own chat row
    carries it, so a grounding aggregate groups by `reservation_id` rather than reading it
    from every row.
    """
    return TurnDimensions(
        thread_depth=sum(1 for row in path if row.role is MessageRole.USER),
        language=language,
    )


async def extract_memory(ctx: dict[str, Any], message_id: str) -> str:
    """§11.3's ADD / UPDATE / DELETE / NOOP judge, for one turn.

    **Claims the turn before spending anything.** The conditional `UPDATE` is the whole
    idempotency guarantee: a retried job finds nothing to claim and returns, so neither a
    duplicate fact nor a duplicated model call is possible.

    **Only the student's own authored turn is a candidate** (§11.8). `candidate_from`
    refuses every other role, which is what keeps externally fetched content — a document,
    a tool result — out of the write path memory poisoning targets.

    **The fact is the message's author's, never the thread creator's** (§16.5). In a shared
    thread the two differ, and filing one student's words in another's memory would be a
    poisoning path between students. The judge is replayed the message's own lineage
    rather than the thread's active path, so "the student's most recent message" is this
    one even after somebody has forked the thread above it.
    """
    runtime = _runtime(ctx)
    turn_id = uuid.UUID(message_id)

    async with runtime.database.session() as session:
        message = await session.get(MessageRow, turn_id)
        if message is None:
            return "missing"
        if lifecycle.candidate_from(message) is None:
            return "not_a_candidate"
        thread = await session.get(Thread, message.thread_id)
        if thread is None:  # pragma: no cover — a message always has its thread
            return "missing"
        user_id = service.author_of(message, thread)
        if not await lifecycle.claim(session, turn_id, lifecycle.now()):
            return "already_extracted"

    async with runtime.database.session() as session:
        existing = lifecycle.comparison_set(await memory_service.active(session, user_id))
        path = await service.lineage(session, message)
        subscription = await resolve_subscription(session, user_id)
        reservation_id = await _reservation_for(session, turn_id)
        student = await session.get(User, user_id)
        language = student.preferred_language.value if student is not None else None
        session.expunge_all()

    if reservation_id is None:
        # No reservation means no turn paid for this work, so there is nothing to
        # attribute it to. Declining is the honest outcome: §18.9's rule is that memory is
        # billed to the student who caused it, and an unattributable call would be neither
        # that nor platform cost.
        logger.info("No reservation for this turn; memory extraction skipped")
        return "unattributable"

    request = InferenceRequest(
        messages=(
            *wire_history(path),
            WireMessage.user(lifecycle.instruction_message(existing)),
        ),
        purpose=Purpose.MEMORY_LIFECYCLE,
        effort=effort_for(Purpose.MEMORY_LIFECYCLE, None),
    )

    try:
        async with runtime.metered.attributed(
            subscription,
            user_id=user_id,
            reservation_id=reservation_id,
            action=AUXILIARY_ACTION,
            dimensions=_dimensions(path, language),
        ) as attributed:
            result = await attributed.parse(request, lifecycle.MemoryJudgement)
    except InferenceError:
        logger.warning("Memory extraction failed; nothing was remembered", exc_info=True)
        return "failed"

    async with runtime.database.session() as session:
        outcome = await lifecycle.apply(
            session, user_id, result.value, source_turn_id=turn_id, existing=existing
        )
        stored_id = outcome.memory.id if outcome.memory is not None else None

    if stored_id is not None and runtime.queue is not None:
        # The one dispatch in the system that does not name its queue, and deliberately.
        # This runs inside a worker, so `runtime.queue` is the pool ARQ built for that
        # process and its default queue is the one the process consumes — which is the
        # post-turn queue `embed_memory` is registered on. Naming it would mean importing
        # `eulen.worker`, which imports this module.
        await runtime.queue.enqueue_job("embed_memory", str(stored_id))
    logger.info("Memory lifecycle resolved", extra={"memory_action": outcome.action.value})
    return outcome.action.value


AUXILIARY_ACTION = MESSAGE_ACTION[ReasoningTemperature.LOW]
"""The action an auxiliary call's cost event is filed under (§18.3).

Auxiliary work carries no action of its own — §18.3 folds it into the weight of the turn
that triggered it — but §25.2's per-call stream files every row against one, so it needs a
label. The cheapest message action is the honest label precisely because this record moves
no bucket: it is a note about what the work was, not a charge for it.
"""


async def _reservation_for(session: AsyncSession, message_id: uuid.UUID) -> uuid.UUID | None:
    """The reservation of the turn this student message belongs to (§18.6).

    Found through the assistant message that answers it, which is where the generation —
    and therefore the reservation — actually hangs.
    """
    found = await session.execute(
        select(Generation.reservation_id)
        .join(MessageRow, MessageRow.id == Generation.message_id)
        .where(MessageRow.parent_message_id == message_id)
        .order_by(Generation.created_at.desc())
        .limit(1)
    )
    reservation_id: uuid.UUID | None = found.scalars().first()
    return reservation_id


async def generate_title(ctx: dict[str, Any], thread_id: str) -> str:
    """§18.3's title call: once per thread, never over a name the student chose.

    **Attributed to the participant whose turn paid for it**, not to the thread's creator:
    `w_aux` was folded into that turn's own reservation, and in a shared thread the first
    turn may be another member's (§16.5's no pooling). The reservation and its payer are
    read from the same generation row, so the two cannot disagree.
    """
    runtime = _runtime(ctx)
    identifier = uuid.UUID(thread_id)

    async with runtime.database.session() as session:
        thread = await session.get(Thread, identifier)
        if thread is None or thread.title_generated:
            return "skipped"
        path = await service.active_path(session, identifier)
        latest = await _latest_turn(session, identifier)
        if not path or latest is None:
            return "skipped"
        user_id, reservation_id = latest
        subscription = await resolve_subscription(session, user_id)
        student = await session.get(User, user_id)
        language = student.preferred_language.value if student is not None else None
        session.expunge_all()

    request = InferenceRequest(
        messages=titles.request_messages(wire_history(path)),
        purpose=Purpose.TITLE,
        effort=effort_for(Purpose.TITLE, None),
    )
    try:
        async with runtime.metered.attributed(
            subscription,
            user_id=user_id,
            reservation_id=reservation_id,
            action=AUXILIARY_ACTION,
            dimensions=_dimensions(path, language),
        ) as attributed:
            completion = await attributed.complete(request)
    except InferenceError:
        logger.warning("Title generation failed; the thread stays untitled", exc_info=True)
        return "failed"

    title = titles.clean(completion.message.content)
    if title is None:
        return "unusable"

    async with runtime.database.session() as session:
        stored = await session.get(Thread, identifier)
        if stored is not None:
            await service.record_generated_title(session, stored, title)
    return "titled"


async def _latest_turn(
    session: AsyncSession, thread_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID] | None:
    """The most recent admitted turn in this thread, as `(payer, reservation_id)`.

    `None` where no turn in the thread holds a reservation — nothing paid for the call the
    thread would cause, so there is nothing to attribute it to.
    """
    found = await session.execute(
        select(Generation.user_id, Generation.reservation_id)
        .join(MessageRow, MessageRow.id == Generation.message_id)
        .where(MessageRow.thread_id == thread_id)
        .order_by(Generation.created_at.desc())
        .limit(1)
    )
    row = found.first()
    if row is None or row.reservation_id is None:
        return None
    return row.user_id, row.reservation_id


async def embed_memory(ctx: dict[str, Any], memory_id: str) -> str:
    """Attach a vector to a fact written or edited without one (§11.4).

    Asynchronous by design: §11.4 says the row "remains readable and rankable with its
    previous embedding in the interim", and this is what closes that interim. An
    unconfigured or unreachable embedding model leaves the row rankable on its other two
    arms (§11.5), which is degradation rather than failure (§11.6).
    """
    runtime = _runtime(ctx)
    if runtime.embed is None:
        return "not_configured"

    identifier = uuid.UUID(memory_id)
    async with runtime.database.session() as session:
        memory = await session.get(UserMemory, identifier)
        if memory is None:
            return "missing"
        content = memory.content

    vector = await runtime.embed(content)
    if vector is None:
        return "unavailable"

    async with runtime.database.session() as session:
        stored = await session.get(UserMemory, identifier)
        if stored is not None:
            await memory_service.apply_embedding(session, stored, vector)
    return "embedded"
