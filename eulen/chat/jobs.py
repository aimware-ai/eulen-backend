"""Running a turn, and what happens after the answer: memory extraction, titling, follow-up
questions and embedding (§7.9, §7.11, §11.3, §11.4, §18.3, §24.3).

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

**Post-turn work is charged to the turn that triggered it, at exactly what it cost** (§9.4
rule 2, §18.3, §18.9). It runs through `MeteredInference.attributed`, which takes §20.2's
admission and charges every call to that turn as it lands (§32.155).
**[DECIDED — founder, 2026-09-27]** The one exception is
the follow-up questions beneath an answer, which are Eulen's own cost by a later decision and run
through `MeteredInference.platform` (§18.9 Group A; founder, 2026-12-14).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import Recorded
from eulen.accounts.ledger import Purpose, TurnDimensions
from eulen.accounts.metering import Action
from eulen.accounts.models import Language, User
from eulen.accounts.service import load_reference_names
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import conductor, follow_ups, script_guard, service, streaming, titles, work
from eulen.chat.models import ANSWERED, Generation, MessageRole, Thread
from eulen.chat.models import Message as MessageRow
from eulen.chat.runtime import ChatRuntime, memory_lexing
from eulen.chat.service import wire_history
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.inference.client import InferenceError, InferenceRequest, answer_of
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import (
    MissingReasoningLevelError,
    UnsupportedReasoningLevelError,
    effort_for,
)
from eulen.inference.runtime import embedding_attempts
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message as WireMessage
from eulen.memory import consolidation, lifecycle
from eulen.memory import service as memory_service
from eulen.memory.models import MemoryStatus, StudentContext, UserMemory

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


async def _turn_dimensions(
    session: AsyncSession, turn_id: uuid.UUID, user_id: uuid.UUID
) -> TurnDimensions | None:
    """`_dimensions` for a job that holds only the turn's id — the fact's embedding (§11.4).

    Depth is read from the turn's own lineage, the path its author saw and the one the fact
    was said on — the same path, and so the same depth, `extract_memory` reports for the
    turn's other calls. Language is the fact's owner's, who is that turn's author (§16.5).

    `None` when the turn's row is gone: absent is the honest shape for a call whose depth
    cannot be known, and `TurnDimensions()` says the same thing (§25.2).
    """
    turn = await session.get(MessageRow, turn_id)
    if turn is None:
        return None
    student = await session.get(User, user_id)
    return _dimensions(
        await service.lineage(session, turn),
        student.preferred_language.value if student is not None else None,
    )


def candidate_from(message: MessageRow) -> str | None:
    """The extractable text of a turn, or `None` where there is none (§11.8).

    **The security boundary, as a function that cannot be talked out of it.** Only a
    `user` role message is a candidate: §11.8 is explicit that content arriving from an
    externally fetched document or a tool result is never a memory-extraction candidate,
    and the roles that carry such content are exactly the ones refused here.

    A caller cannot pass a document's text directly either, because the parameter is a
    persisted message row rather than a string — the type is part of the boundary.

    It lives here rather than in `memory` because it is a rule about *this* block's rows:
    what a turn is, which roles it has and whether it was deleted are all `chat`'s to say,
    and a lower layer reading these columns upward was the edge `EULEN_MODULAR_MONOLITH.md`
    B7 removes.
    """
    if message.role is not MessageRole.USER:
        return None
    if message.deleted_at is not None:
        # A student who deleted a turn has withdrawn it from Eulen's view of them
        # (§7.4), and extracting a lasting fact from it afterwards would be the one
        # place soft delete failed to mean what it says.
        return None
    content = message.content.strip()
    return content or None


def stale_turn(message: MessageRow, context_changed_at: datetime | None) -> bool:
    """Whether the student's university or major changed after this message was written.

    Such a message was written under a context the profile no longer names, and the job that
    reads it reads the profile as it stands now. Anchoring what it learns to that profile
    would file a fact about the old programme under the new one, where it would be applied
    to every answer; anchoring it to nothing would apply it everywhere. Neither is true, and
    the honest outcome is to decline: a durable fact is one the student will say again, and a
    wrongly filed one is applied until they notice (§11.7).

    Compared on the instants alone: `context_changed_at` is set by the same transaction that
    changes the ids, so a message stored before it is a message the change postdates.
    """
    return context_changed_at is not None and message.created_at < context_changed_at


async def claim(session: AsyncSession, message_id: uuid.UUID, at: datetime) -> bool:
    """Claim a turn for extraction, or report that it was already claimed (§11.3).

    One conditional `UPDATE`, which is the whole of the idempotency guarantee: two workers
    racing on the same turn produce one winner, and a retried job finds nothing to claim.
    Testing and setting in separate statements would leave exactly the window that makes a
    duplicated fact possible.

    `memory_extracted_at` is a column on this block's own `messages` row, so the claim is
    made by the block that owns it (§11.3, `EULEN_MODULAR_MONOLITH.md` B7).
    """
    result = await session.execute(
        update(MessageRow)
        .where(MessageRow.id == message_id, MessageRow.memory_extracted_at.is_(None))
        .values(memory_extracted_at=at)
        .returning(MessageRow.id)
    )
    await session.flush()
    # `RETURNING` rather than `rowcount`: the driver's row count is typed as optional on
    # a generic `Result`, and a claim that cannot be read back is a claim nobody can act
    # on. One row means this worker won it; none means somebody already had.
    return result.scalars().first() is not None


async def extract_memory(ctx: dict[str, Any], message_id: str) -> str:
    """§11.3's ADD / UPDATE / DELETE / NOOP judge, for one turn.

    **One message may change several facts** (`lifecycle.MAX_OPERATIONS`): every operation the
    judge gives is applied in one transaction, each new or rewritten fact queues its own
    embedding, and what it returns is `lifecycle.summary` of them — `noop`, one action, or
    several joined by `+`.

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

    **A fact is filed under the university and major the student is in when it is learned**
    (§11.7), so the job refuses to learn across a change of either: a turn written before
    `users.context_changed_at` is declined before anything is spent, and an answer the judge
    gave while the student changed context is dropped rather than applied.
    """
    runtime = _runtime(ctx)
    turn_id = uuid.UUID(message_id)

    async with runtime.database.session() as session:
        message = await session.get(MessageRow, turn_id)
        if message is None:
            return "missing"
        candidate = candidate_from(message)
        if candidate is None:
            return "not_a_candidate"
        thread = await session.get(Thread, message.thread_id)
        if thread is None:  # pragma: no cover — a message always has its thread
            return "missing"
        if thread.kit_key_id is not None:
            return "not_a_candidate"
        user_id = service.author_of(message, thread)
        if not await claim(session, turn_id, lifecycle.now()):
            return "already_extracted"

    async with runtime.database.session() as session:
        student = await session.get(User, user_id)
        if student is None:  # pragma: no cover — a message's author is an account
            return "missing"
        if stale_turn(message, student.context_changed_at):
            # Written under a university or major the profile no longer names (§11.7): its
            # facts cannot be anchored to a context truthfully, so none are taken. Declined
            # before anything is spent, and the claim above keeps it declined.
            logger.info("Memory extraction skipped; the student's context changed since the turn")
            return "context_changed"
        path = await service.lineage(session, message)
        subscription = await resolve_subscription(session, user_id)
        reservation_id = await _reservation_for(session, turn_id)
        language = student.preferred_language.value
        timezone_name = student.timezone
        context = memory_service.context_of(student)
        university, major = await load_reference_names(
            session, student, arabic=student.preferred_language is Language.AR
        )
        session.expunge_all()

    if reservation_id is None:
        # No reservation means no turn paid for this work, so there is nothing to
        # attribute it to. Declining is the honest outcome: §18.9's rule is that memory is
        # billed to the student who caused it, and an unattributable call would be neither
        # that nor platform cost.
        logger.info("No reservation for this turn; memory extraction skipped")
        return "unattributable"

    # The judge compares the message against the facts closest to it (§11.3, B6), which needs
    # the message's vector. Post-turn work of the turn that said it, so charged to that
    # turn like the fact's own embedding; without one the ranking keeps its
    # keyword and recency arms (§11.6).
    vector: list[float] | None = None
    if runtime.embed is not None:
        vector = await _post_turn_vector(
            runtime, candidate, user_id, reservation_id, _dimensions(path, language)
        )
    async with runtime.database.session() as session:
        existing = await memory_service.comparison_set(
            session,
            user_id,
            message=candidate,
            limit=lifecycle.COMPARISON_LIMIT,
            lexing=memory_lexing(runtime.settings),
            embedding=vector,
            embedding_model=runtime.settings.embedding_model if vector is not None else None,
        )
        # Snapshots for the prompt, detached across the call; `lifecycle.apply` changes the
        # row as it stands then, never one of these.
        session.expunge_all()

    # §9.4 rule 1: region A and the conversation, then the instruction. That is the prefix the
    # router just persisted in the cache, except where the turn sent what is left out here: who
    # wrote each message of a shared thread, a file, or a compaction summary.
    request = InferenceRequest(
        messages=(
            region_a(student.preferred_language),
            *wire_history(path),
            WireMessage.user(
                lifecycle.instruction_message(
                    existing,
                    role=student.role,
                    university=university[1] if university is not None else None,
                    major=major[1] if major is not None else None,
                )
            ),
        ),
        purpose=Purpose.MEMORY_LIFECYCLE,
        effort=effort_for(Purpose.MEMORY_LIFECYCLE, None, runtime.metered.client.levels),
    )

    try:
        async with runtime.metered.attributed(
            subscription,
            user_id=user_id,
            reservation_id=reservation_id,
            dimensions=_dimensions(path, language),
        ) as attributed:
            result = await attributed.parse(request, lifecycle.MemoryJudgements)
    except InferenceError:
        logger.warning("Memory extraction failed; nothing was remembered", exc_info=True)
        return "failed"

    async with runtime.database.session() as session:
        current = await session.get(User, user_id)
        if current is None or memory_service.context_of(current) != context:
            # The student changed university or major while the judge was answering. What it
            # decided was decided against the context they have just left, so none of it is
            # applied — the same reasoning as `stale_turn`, for the window the call itself
            # opens. The call was made and is charged: it was work the turn caused (§18.9).
            logger.info("Memory extraction dropped; the student's context changed mid-call")
            return "context_changed"
        outcomes = await lifecycle.apply_all(
            session,
            user_id,
            result.value,
            source_turn_id=turn_id,
            existing=existing,
            context=context,
        )
        stored_ids = [
            stored_id
            for outcome in outcomes
            if (stored_id := _to_embed(outcome, runtime.settings.embedding_model)) is not None
        ]

    for stored_id in stored_ids:
        # One job per fact, so a vector that fails to land costs that fact its vector arm only.
        await runtime.dispatch_embedding(stored_id, panel=False)
    resolved = lifecycle.summary(outcomes)
    logger.info("Memory lifecycle resolved", extra={"memory_action": resolved})
    try:
        await _review(
            runtime,
            user_id=user_id,
            subscription=subscription,
            reservation_id=reservation_id,
            dimensions=_dimensions(path, language),
            context=context,
            timezone_name=timezone_name,
        )
    except Exception:
        # The judge's facts are committed; a review that fails costs the review, which the next
        # turn's job asks again, and never what this turn learned.
        logger.warning("Memory review failed; the store is unchanged", exc_info=True)
    return resolved


async def _review(
    runtime: ChatRuntime,
    *,
    user_id: uuid.UUID,
    subscription: Subscription,
    reservation_id: uuid.UUID,
    dimensions: TurnDimensions,
    context: StudentContext,
    timezone_name: str | None,
) -> None:
    """The store's occasional review, after the judge and charged to the same turn
    (`memory.consolidation`, §11.3).

    **Asked only when due** (`consolidation.due`): most turns read the student's facts, find
    nothing due, and spend nothing. Post-turn work of the turn that caused it, like the judge, so
    charged to that turn (§18.9) and labelled with its dimensions.

    **Dropped across a change of context**, for `extract_memory`'s reason (§11.7): the facts it
    read were those that applied before the move, and retiring one against the facts of a
    context the student has left would retire it for disagreeing with a record, not with them.
    """
    moment = lifecycle.now()
    async with runtime.database.session() as session:
        facts = await memory_service.review_set(session, user_id)
        session.expunge_all()
    if not consolidation.due(facts, moment):
        return
    request = InferenceRequest(
        messages=(
            WireMessage.user(
                consolidation.review_message(
                    facts, consolidation.local_today(moment, timezone_name)
                )
            ),
        ),
        purpose=Purpose.MEMORY_LIFECYCLE,
        effort=effort_for(Purpose.MEMORY_LIFECYCLE, None, runtime.metered.client.levels),
    )
    try:
        async with runtime.metered.attributed(
            subscription,
            user_id=user_id,
            reservation_id=reservation_id,
            dimensions=dimensions,
        ) as attributed:
            result = await attributed.parse(request, consolidation.ReviewJudgement)
    except InferenceError:
        logger.warning("Memory review failed; the store is unchanged", exc_info=True)
        return
    async with runtime.database.session() as session:
        current = await session.get(User, user_id)
        if current is None or memory_service.context_of(current) != context:
            logger.info("Memory review dropped; the student's context changed mid-call")
            return
        retired = await consolidation.apply(session, user_id, result.value, shown=facts, at=moment)
    logger.info(
        "Memory reviewed", extra={"reviewed_count": len(facts), "retired_count": len(retired)}
    )


def _to_embed(outcome: lifecycle.Outcome, model: str | None) -> uuid.UUID | None:
    """The fact the judge's outcome left needing a vector, or `None` (§11.4).

    **Only new words need one.** An `add` writes them and an `update` replaces them (clearing
    the old vector, `service.edit`); a `delete` is a supersession, and the fact it returns is
    retired — embedding it would buy a vector nothing ranks and charge the turn's student for
    it (§18.9). A `noop` changed nothing. The fact must still need one as it stands
    (`service.needs_embedding`), so a write that kept its vector enqueues nothing either.
    """
    if outcome.action not in (lifecycle.MemoryAction.ADD, lifecycle.MemoryAction.UPDATE):
        return None
    memory = outcome.memory
    if memory is None or not memory_service.needs_embedding(memory, model):
        return None
    return memory.id


async def _post_turn_vector(
    runtime: ChatRuntime,
    text: str,
    user_id: uuid.UUID,
    reservation_id: uuid.UUID,
    dimensions: TurnDimensions | None,
) -> list[float] | None:
    """Embed `text` as post-turn work of the turn it came from (§11.3, §32.108).

    Cleared against the student's ceiling first, and charged to the turn. No clearance
    is no vector: the ranking keeps its keyword and recency arms (§11.6).
    """
    assert runtime.embed is not None
    model = runtime.settings.embedding_model
    assert model is not None  # `runtime.embed` exists only beside a model
    credits_service = runtime.metered.credits
    clearance = await credits_service.open_compute_call(
        user_id=user_id,
        reservation_id=reservation_id,
        model=model,
        estimated_input_tokens=count_text(text) * embedding_attempts(runtime.settings),
        now=datetime.now(UTC),
    )
    if not clearance.allowed:
        logger.info("No clearance for this embedding; its text ranks without a vector")
        return None
    embedded = await runtime.embed(text)
    exposure = () if clearance.exposure is None else (clearance.exposure,)
    await credits_service.charge_post_turn(
        reservation_id=reservation_id,
        calls=tuple(Recorded(call=call) for call in embedded.calls),
        at=datetime.now(UTC),
        dimensions=dimensions,
        resolved=exposure if embedded.calls else (),
        unresolved=() if embedded.calls else exposure,
    )
    return embedded.vectors[0] if embedded.vectors else None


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


UNNAMED_AUTHOR = "a participant"
"""How a shared thread's member with no display name is named to the evaluator — never an id the
group has not seen (§26.3), the fallback the conversation itself uses."""


async def maintain_work_record(ctx: dict[str, Any], message_id: str) -> str:
    """Bring a conversation's work record up to date after an answer (§8.6.1, §32.123).

    `message_id` is the answer. **Asked only when due** (`work.due`): most answers find their
    record current, or their conversation too short, and spend nothing. When it is due, the
    version covering the thread through this answer is **claimed before anything is spent**
    (`work.claim`), so a retried job — §24.3 assumes at-least-once — makes no second call.

    **The evaluator is not the author.** It reads the record as it stands and the newest
    messages, numbered, and proposes changes; `work.apply` keeps only what the messages prove —
    the objective from the student's own words, a requirement met only on the words of an answer
    that delivered it — and counts what it refused.

    **Charged to the turn that caused it, at its own level** (§9.4 rule 2, §18.9): post-turn work
    of the answer's turn, charged to that turn, like the memory judge; at the level the turn
    ran at, as compaction is, because judging delivered work against requirements is not
    classification. A turn with no reservation causes nothing chargeable and is declined.

    **A failure costs a refresh, never the record**: the claim stays empty and is never read, and
    the next answer that is due asks again.
    """
    runtime = _runtime(ctx)
    answer_id = uuid.UUID(message_id)
    async with runtime.database.session() as session:
        answer = await session.get(MessageRow, answer_id)
        if (
            answer is None
            or answer.role is not MessageRole.ASSISTANT
            or answer.deleted_at is not None
            or not answer.content
        ):
            return "not_a_candidate"
        thread = await session.get(Thread, answer.thread_id)
        if thread is None:  # pragma: no cover — a message always has its thread
            return "missing"
        if thread.kit_key_id is not None:
            return "not_a_candidate"
        path = await service.lineage(session, answer)
        shown = work.numbered(path)
        latest = await work.latest_on(session, thread.id, [row.id for row in path])
        if not work.due(shown, latest):
            return "not_due"
        generation = await _generation_of(session, answer.id)
        if generation is None or generation.reservation_id is None:
            return "unattributable"
        claimed = await work.claim(session, thread_id=thread.id, through=answer)
        if claimed is None:
            return "already_claimed"
        user_id = service.author_of(answer, thread)
        student = await session.get(User, user_id)
        subscription = await resolve_subscription(session, user_id)
        labels = await _authors(session, thread, shown)
        reservation_id = generation.reservation_id
        level = generation.reasoning_effort
        language = student.preferred_language.value if student is not None else None
        session.expunge_all()

    try:
        effort = effort_for(Purpose.WORK_RECORD, level, runtime.metered.client.levels)
    except (MissingReasoningLevelError, UnsupportedReasoningLevelError):
        logger.info("The turn's level is no longer offered; its work record is not refreshed")
        return "level_unavailable"
    record = latest.record if latest is not None else work.Record()
    shown_now = work.window(
        work.since(shown, latest.through_message_id if latest is not None else None)
    )
    request = InferenceRequest(
        messages=(WireMessage.user(work.maintenance_message(record, shown_now, label=labels)),),
        purpose=Purpose.WORK_RECORD,
        effort=effort,
    )
    try:
        async with runtime.metered.attributed(
            subscription,
            user_id=user_id,
            reservation_id=reservation_id,
            dimensions=_dimensions(path, language),
        ) as attributed:
            result = await attributed.parse(request, work.WorkUpdate)
            # The record is read on every later turn of the work, so Chinese characters the
            # messages do not hold are written again before it is kept (§32.154).
            changes = await script_guard.Guard(
                script_guard.shown(request.messages),
                request.purpose,
                attributed.complete,
                attributed.levels,
                person="\n".join(
                    item.text for item in shown_now if item.row.role is MessageRole.USER
                ),
            ).value(result.value)
    except InferenceError:
        logger.warning("The work record could not be refreshed; it stays as it was", exc_info=True)
        return "failed"

    applied = work.apply(record, changes, shown_now)
    async with runtime.database.session() as session:
        await work.store(session, claimed, applied.record)
    logger.info(
        "Work record refreshed",
        extra={
            "work_refused_changes": applied.refused,
            "work_has_objective": applied.record.objective is not None,
            "work_complete": applied.record.complete(),
        },
    )
    return "recorded" if applied.record.objective is not None else "no_work"


async def _authors(
    session: AsyncSession, thread: Thread, shown: Sequence[work.Shown]
) -> dict[uuid.UUID, str] | None:
    """Each student message's author, by name, in a shared thread (§16.5.1); `None` in a private
    one, whose every student message is the one student's."""
    if thread.shared_thread_id is None:
        return None
    rows = [item.row for item in shown if item.row.role is MessageRole.USER]
    authors = {service.author_of(row, thread) for row in rows}
    found = await session.execute(
        select(User.id, User.display_name).where(User.id.in_(tuple(authors)))
    )
    names = {user_id: name for user_id, name in found.all() if name}
    return {row.id: names.get(service.author_of(row, thread), UNNAMED_AUTHOR) for row in rows}


async def generate_title(ctx: dict[str, Any], message_id: str) -> str:
    """§18.3's title call: once per thread, never over a name the student chose.

    `message_id` is the answer the title follows. **Charged to the participant whose turn it
    was** — not to the thread's creator, nor to the member whose message is answered next
    (§16.5's no pooling). The reservation, its payer and the conversation read are all that
    answer's, so they cannot disagree.
    """
    runtime = _runtime(ctx)
    answer_id = uuid.UUID(message_id)

    async with runtime.database.session() as session:
        answer = await session.get(MessageRow, answer_id)
        if answer is None:
            return "skipped"
        thread = await session.get(Thread, answer.thread_id)
        if thread is None or thread.title_generated or thread.kit_key_id is not None:
            return "skipped"
        path = await service.lineage(session, answer)
        generation = await _generation_of(session, answer.id)
        if not path or generation is None or generation.reservation_id is None:
            return "skipped"
        user_id, reservation_id = generation.user_id, generation.reservation_id
        subscription = await resolve_subscription(session, user_id)
        student = await session.get(User, user_id)
        language = student.preferred_language.value if student is not None else None
        session.expunge_all()

    request = InferenceRequest(
        messages=titles.request_messages(
            (
                region_a(student.preferred_language if student is not None else Language.EN),
                *wire_history(path),
            )
        ),
        purpose=Purpose.TITLE,
        effort=effort_for(Purpose.TITLE, None, runtime.metered.client.levels),
    )
    try:
        async with runtime.metered.attributed(
            subscription,
            user_id=user_id,
            reservation_id=reservation_id,
            dimensions=_dimensions(path, language),
        ) as attributed:
            completion = await attributed.complete(request)
        named = answer_of(completion)
    except InferenceError:
        logger.warning("Title generation failed; the thread stays untitled", exc_info=True)
        return "failed"

    title = titles.clean(named)
    # A title in Chinese characters the conversation does not hold names it after nothing the
    # person wrote (§32.154): the thread stays untitled, as it does for an empty answer.
    if title is None or script_guard.strays(
        title,
        # Without the last message, which is the instruction to name the conversation.
        person=script_guard.asked(request.messages[:-1]),
        given=script_guard.shown(request.messages, answers=True),
    ):
        return "unusable"

    async with runtime.database.session() as session:
        stored = await session.get(Thread, thread.id)
        if stored is not None:
            await service.record_generated_title(session, stored, title)
    return "titled"


async def generate_follow_ups(ctx: dict[str, Any], message_id: str) -> str:
    """Write up to three next questions beneath a finished answer (§7.11, §32.124).

    `message_id` is the answer. **Only an ordinary chat answer that was delivered whole**: the
    latest generation behind it is a `chat` one that ended `complete` or `truncated` — never a
    stopped or failed answer, a Deep Research report, a task's result or a Council's. The call
    reads the question that answer answered and the answer, nothing else (`follow_ups`), so the
    questions are the same for every reader of a shared thread.

    **Eulen's own cost, never the student's** (§18.9 Group A, founder decision 2026-12-14): made
    through `MeteredInference.platform`, recorded on the platform stream, and charged to no
    bucket or ceiling of the student's. Off entirely while `follow_ups_enabled` is.

    **Never fails the turn and never delays it**: it runs after the answer's `done`, and a
    failure is logged and leaves the answer without questions. Idempotent enough for §24.3's
    at-least-once delivery: an answer that already has questions is left alone. The questions are
    also written onto a departed member's copy of the answer (`service.snapshot`), and each thread
    that holds one is told on its activity stream (`streaming.follow_ups`).
    """
    runtime = _runtime(ctx)
    if not runtime.settings.follow_ups_enabled:
        return "disabled"
    answer_id = uuid.UUID(message_id)
    async with runtime.database.session() as session:
        answer = await session.get(MessageRow, answer_id)
        if (
            answer is None
            or answer.role is not MessageRole.ASSISTANT
            or answer.deleted_at is not None
            or not answer.content
            or answer.parent_message_id is None
        ):
            return "not_a_candidate"
        if answer.follow_ups:
            return "already_written"
        generation = await _generation_of(session, answer.id)
        if (
            generation is None
            or generation.purpose != Purpose.CHAT
            or generation.status not in ANSWERED
        ):
            return "not_a_candidate"
        question = await session.get(MessageRow, answer.parent_message_id)
        if question is None or question.role is not MessageRole.USER or not question.content:
            return "not_a_candidate"
        asked = question.content
        written = answer.content
        student = generation.user_id
        thread = await session.get(Thread, answer.thread_id)
        if thread is not None and thread.kit_key_id is not None:
            return "not_a_candidate"
        private = thread is not None and thread.shared_thread_id is None
        asker = await session.get(User, student) if private else None
        role = asker.role if asker is not None else None
        session.expunge_all()

    request = follow_ups.build_request(asked, written, runtime.metered.client.levels, role)
    try:
        async with runtime.metered.platform(on_behalf_of=student) as platform:
            result = await platform.parse(request, follow_ups.Suggested)
    except InferenceError:
        logger.warning(
            "Follow-up questions could not be written; the answer has none", exc_info=True
        )
        return "failed"

    # A question in Chinese characters neither the question asked nor its answer holds is not
    # one to put beneath that answer (§32.154).
    given = script_guard.shown(request.messages)
    questions = follow_ups.clean(
        [
            proposed
            for proposed in result.value.questions
            if not script_guard.strays(proposed, person=asked, given=given)
        ],
        asked=asked,
    )
    if not questions:
        return "none"
    async with runtime.database.session() as session:
        threads = await service.record_follow_ups(session, answer_id, questions)
    for thread_id, shown_id in threads:
        try:
            await runtime.activity.publish(
                str(thread_id),
                streaming.follow_ups(message_id=str(shown_id), questions=questions),
            )
        except BROKER_UNAVAILABLE:
            logger.warning(
                "Follow-up questions could not be announced; the thread shows them when read",
                exc_info=True,
            )
    return "written"


async def _generation_of(session: AsyncSession, answer_id: uuid.UUID) -> Generation | None:
    """The generation that wrote an answer — who paid for it, under which reservation, at which
    level."""
    found = await session.execute(
        select(Generation)
        .where(Generation.message_id == answer_id)
        .order_by(Generation.created_at.desc())
        .limit(1)
    )
    return found.scalar_one_or_none()


async def embed_memory(ctx: dict[str, Any], memory_id: str, *, panel: bool = False) -> str:
    """Attach a vector to a fact written or edited without one (§11.4).

    Asynchronous by design: §11.4 makes the row rankable on its keyword and recency arms
    until this runs, and this is what closes that interim. An
    unconfigured or unreachable embedding model leaves the row rankable on its other two
    arms (§11.5), which is degradation rather than failure (§11.6).

    **Charged to whoever caused it** (§18.9). A fact the memory judge remembered is post-turn
    work of the turn that remembered it, charged to that turn. A fact the student
    wrote or corrected in the panel (`panel`) was caused by no turn — or by one whose work
    finished long ago — so it is its own small action, charged exactly.

    **Nothing is bought for a fact that no longer needs it** (`service.needs_embedding`): one
    superseded or deleted since the job was queued, or already embedded by the configured model
    — a retried job, a re-embedding pass that got there first. Decided before any admission,
    call or charge, so neither the student nor Eulen pays for a vector nothing would read.
    """
    runtime = _runtime(ctx)
    if runtime.embed is None:
        return "not_configured"

    identifier = uuid.UUID(memory_id)
    async with runtime.database.session() as session:
        memory = await session.get(UserMemory, identifier)
        if memory is None:
            return "missing"
        if memory.status is not MemoryStatus.ACTIVE:
            return "superseded"
        if not memory_service.needs_embedding(memory, runtime.settings.embedding_model):
            return "already_embedded"
        content = memory.content
        user_id = memory.user_id
        dimensions: TurnDimensions | None = None
        reservation_id = None
        if not panel and memory.source_turn_id is not None:
            reservation_id = await _reservation_for(session, memory.source_turn_id)
            if reservation_id is not None:
                dimensions = await _turn_dimensions(session, memory.source_turn_id, user_id)
    if reservation_id is None:
        return await _embed_for_the_panel(runtime, identifier, user_id, content)

    vector = await _post_turn_vector(runtime, content, user_id, reservation_id, dimensions)
    if vector is None:
        return "unavailable"

    async with runtime.database.session() as session:
        stored = await _embeddable(session, user_id, identifier, content)
        if stored is None:
            return "superseded"
        if runtime.settings.embedding_model is not None:
            await memory_service.apply_embedding(
                session, stored, vector, model=runtime.settings.embedding_model
            )
    return "embedded"


async def _embeddable(
    session: AsyncSession, user_id: uuid.UUID, memory_id: uuid.UUID, content: str
) -> UserMemory | None:
    """The fact, locked, while it is still active and says the words that were embedded — else
    `None`.

    The vector was computed outside any transaction, from the words read before the call. A
    fact superseded or deleted meanwhile is never ranked again, and one rewritten is not
    described by it: written anyway, the vector would rank the new words by the old ones, and
    the job the edit enqueued could finish first and then be overwritten by this stale vector.
    The edit's own job embeds the words that stand.
    """
    stored = await memory_service.locked(session, user_id, memory_id)
    if stored is None or stored.status is not MemoryStatus.ACTIVE or stored.content != content:
        return None
    return stored


async def _embed_for_the_panel(
    runtime: ChatRuntime, identifier: uuid.UUID, user_id: uuid.UUID, content: str
) -> str:
    """Embed a fact the student wrote or corrected, as its own action (§11.4, §18.9).

    Admitted while the student's windows have something left, charged exactly once the
    vector is stored, and released — Eulen's — when the provider answered nothing, the fact
    was deleted meanwhile or the job was cut short. A refused admission leaves the fact
    rankable on its other two arms, which is §11.6's degradation rather than a failure.
    """
    assert runtime.embed is not None
    model = runtime.settings.embedding_model
    if model is None:  # pragma: no cover — `runtime.embed` exists only beside a model
        return "not_configured"
    # §6.2 holds at the job as well as at the route: a fact written before verification, or
    # a job already queued when the account is found unverified, must not open an action,
    # call the provider or settle. The row stays rankable on its other two arms (§11.6).
    async with runtime.database.session() as session:
        student = await session.get(User, user_id)
        verified = student is not None and student.email_verified_at is not None
    if not verified:
        logger.info("A fact's embedding was skipped: the account has not verified its email")
        return "unverified"
    metering = runtime.metered.credits
    now = datetime.now(UTC)
    if await metering.fuse.closed(metering.model_account(model), now):
        logger.info(
            "The provider's daily spend ceiling is reached; the fact ranks without a vector"
        )
        return "refused"
    async with runtime.database.session() as session:
        subscription = await resolve_subscription(session, user_id)
    admission = await metering.reserve(subscription, action=Action.MEMORY_EMBEDDING, now=now)
    reservation = admission.reservation
    if reservation is None:
        logger.info("This fact's embedding was not admitted; it ranks without a vector")
        return "refused"

    outcome = "refused"
    calls: tuple[Recorded, ...] = ()
    cleared: tuple[uuid.UUID, ...] = ()
    try:
        # Cleared against the cost ceiling as the post-turn embedding is (`_post_turn_vector`,
        # §32.108): small as it is, no billed call leaves unchecked.
        clearance = await metering.open_compute_call(
            user_id=user_id,
            reservation_id=reservation.id,
            model=model,
            estimated_input_tokens=count_text(content) * embedding_attempts(runtime.settings),
            now=now,
        )
        if clearance.allowed:
            cleared = () if clearance.exposure is None else (clearance.exposure,)
            outcome = "unavailable"
            embedded = await runtime.embed(content)
            calls = tuple(Recorded(call=call) for call in embedded.calls)
            if embedded.vectors:
                async with runtime.database.session() as session:
                    stored = await _embeddable(session, user_id, identifier, content)
                    if stored is not None:
                        await memory_service.apply_embedding(
                            session, stored, embedded.vectors[0], model=model
                        )
                outcome = "superseded" if stored is None else "embedded"
        else:
            logger.info("No clearance for this fact's embedding; it ranks without a vector")
    finally:
        async with runtime.database.session() as session:
            subscription = await resolve_subscription(session, user_id)
            if outcome == "embedded":
                await metering.settle(
                    session,
                    subscription,
                    reservation=reservation,
                    calls=calls,
                    at=now,
                    resolved=cleared,
                )
            else:
                # A call that was cleared and reported nothing may have been billed all the
                # same (`_post_turn_vector`): its bound stays on the action's record.
                await metering.release(
                    session,
                    subscription,
                    reservation=reservation,
                    calls=calls,
                    at=now,
                    resolved=cleared if calls else (),
                    unresolved=() if calls else cleared,
                )
    return outcome
