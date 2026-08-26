"""One chat turn, end to end (§7.2, §7.5, §8, §11.5, §11.6, §18.5, §20).

**The order of operations is the architecture, and every step is here because a document
fixes its position:**

1. **Persist the student's message, then open the `generations` row — before any expensive
   work** (§7.2). If the expensive step fails or the process dies, the received input
   survives, and a client can reattach to a generation it has already been charged a
   reservation for.
2. **Reserve credits before the work** (§18.5), through `MeteredInference`, which refuses
   with the typed, honest response §18.8 requires rather than a generic error.
3. **Retrieve memory, degrading rather than failing** (§11.6). A memory-store timeout
   answers the turn without memory; it never fails it.
4. **Assemble the context** (§8), which raises rather than shipping a truncated safety
   layer (§8.4).
5. **Stream**, mirroring every chunk to Redis so a dropped connection can resume (§7.5).
6. **Persist the assembled answer** and reconcile the estimate against the provider's own
   token count (§8.7).
7. **Then, off the response path**, extract memory (§11.3) and title the thread (§18.3).

**Nothing after the answer may fail the answer.** Steps 1–6 are the turn; step 7 is
enqueued work, and a failure there costs a fact or a thread's name rather than a student
their turn. That split is §11.3's "never blocking the response" and §11.6's degradation
posture, applied to every post-turn job rather than only to memory.

**No database transaction is open across the provider call.** Each step takes its own
short session, for the reason `inference/metered.py` records: a turn that held a
connection for the length of a High-reasoning generation would make the pool, rather than
§20.2's semaphore, the concurrency limit.

**Alternative responses vary sampling, with no user-facing setting** (§7.3).
`ALTERNATIVE_TEMPERATURE` is what "the backend varies sampling itself" means concretely —
a value the client neither sends nor sees.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.errors import ErrorCode
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import MESSAGE_ACTION
from eulen.accounts.models import Language, ReasoningTemperature, Role, User
from eulen.accounts.subscriptions import Subscription
from eulen.chat import service, streaming
from eulen.chat.models import Generation, GenerationStatus, MessageRole, Thread
from eulen.chat.models import Message as MessageRow
from eulen.chat.streaming import Event, GenerationStream
from eulen.data.engine import Database
from eulen.inference import context as assembly
from eulen.inference.client import (
    ContentDelta,
    Finished,
    InferenceError,
    InferenceRequest,
    ReasoningDelta,
    StreamEvent,
    UsageReported,
)
from eulen.inference.metered import MeteredInference
from eulen.inference.reasoning import effort_for
from eulen.inference.tokens import reconcile
from eulen.inference.wire import Message as WireMessage
from eulen.memory import service as memory_service

logger = logging.getLogger(__name__)

ALTERNATIVE_TEMPERATURE: Final = 0.9
"""The sampling temperature an alternative response is generated at (§7.3).

**The backend varies sampling itself; no user-facing setting is involved, and none is
required** — §7.3 states that as a decision, so this is not a knob and appears in no
request body and no response. A first answer takes the provider's own default; an
alternative asks for a different one, which is the whole of what "alternative" means here.
"""

EmbedFn = Callable[[str], Awaitable[list[float] | None]]
"""How the runner obtains a query embedding, or `None` where it cannot.

A callable rather than a client, so the turn path depends on the *capability* rather than
on the provider — and so §11.6's degradation has somewhere honest to land: a deployment
with no embedding model configured passes `None` and the vector arm simply does not rank.
"""


@dataclass(slots=True)
class TurnRecord:
    """What one turn produced, for persistence and for the ledger."""

    content: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    usage_input: int = 0
    usage_cached: int = 0
    usage_output: int = 0
    provider_request_id: str | None = None

    @property
    def answer(self) -> str:
        return "".join(self.content)

    @property
    def trace(self) -> str | None:
        return "".join(self.reasoning) or None


@dataclass(frozen=True, slots=True)
class Prepared:
    """A turn that has been persisted and is ready to run (§7.2)."""

    thread: Thread
    user_message_id: uuid.UUID
    assistant_message_id: uuid.UUID
    generation_id: uuid.UUID
    assembled: assembly.Assembly
    temperature: float | None
    dial: ReasoningTemperature


def language_of(user: User) -> Language:
    """The interface language region A's clause is chosen by (§22.2)."""
    return user.preferred_language


def profile_of(user: User, university: str | None, major: str | None) -> assembly.Profile:
    """§8.3's user-specific prompt inputs, assembled from the account (§32.30).

    Deterministic and absence-tolerant: every profile field is independently optional
    (§5.4), and a student who entered nothing produces no region B rather than an empty
    one.
    """
    return assembly.Profile(
        display_name=user.display_name,
        role=user.role.value if isinstance(user.role, Role) else None,
        university=university,
        major=major,
        residence=user.residence,
    )


def wire_history(path: Sequence[MessageRow]) -> tuple[WireMessage, ...]:
    """The active path as wire messages — §8.2's region C.

    `system_note` rows are dropped rather than translated: they are Eulen's own
    interjections to the student (§5.6), not turns the model produced or was given, and
    §9.3's wire vocabulary has no role for one. Assistant rows carry their
    `reasoning_content` back, which is §9.3's round-trip rule met from storage.
    """
    wire: list[WireMessage] = []
    for row in path:
        if row.role is MessageRole.USER:
            wire.append(WireMessage.user(row.content))
        elif row.role is MessageRole.ASSISTANT:
            wire.append(
                WireMessage.assistant_from_provider(
                    row.content, reasoning_content=row.reasoning_content
                )
            )
    return tuple(wire)


def translate(event: StreamEvent, record: TurnRecord) -> list[Event]:
    """Fold one provider event into the record and say what the client should see.

    `reasoning` is a **separate channel** from `delta`, so a client renders a thinking
    view distinctly from the answer (**[DECIDED — founder, 2026-08-26]**; see
    `streaming.EventKind.REASONING`).

    `Finished` produces no client event of its own: the stream's `done` is emitted once
    the answer has actually been persisted, so a client that acted on it can rely on the
    message being readable.
    """
    if isinstance(event, ContentDelta):
        record.content.append(event.text)
        return [streaming.delta(event.text)]
    if isinstance(event, ReasoningDelta):
        record.reasoning.append(event.text)
        return [streaming.reasoning(event.text)]
    if isinstance(event, UsageReported):
        record.usage_input = event.usage.input_tokens
        record.usage_cached = event.usage.cached_input_tokens
        record.usage_output = event.usage.output_tokens
        return [
            streaming.usage(
                input_tokens=event.usage.input_tokens,
                cached_input_tokens=event.usage.cached_input_tokens,
                output_tokens=event.usage.output_tokens,
            )
        ]
    if isinstance(event, Finished):
        record.provider_request_id = event.provider_request_id
    return []


class TurnRunner:
    """The one path a chat turn takes.

    Assembled once per process beside the other runtime collaborators. It holds no
    per-turn state, which is what lets two replicas serve reattachments to each other's
    generations.
    """

    def __init__(
        self,
        *,
        database: Database,
        metered: MeteredInference,
        stream: GenerationStream,
        context_budget: int,
        attachment_byte_budget: int,
        embed: EmbedFn | None = None,
    ) -> None:
        self._database = database
        self._metered = metered
        self._stream = stream
        self._budget = context_budget
        self._attachment_budget = attachment_byte_budget
        self._embed = embed

    async def memories(
        self, session: AsyncSession, user_id: uuid.UUID, query: str
    ) -> tuple[str, ...]:
        """The turn's bounded memory selection, or nothing (§11.5, §11.6).

        **Degrades, never fails.** §11.6 is explicit that a memory-store timeout degrades
        the turn to "answer without injected memory" rather than failing it — the same
        "queue, never hard-fail" instinct §20 applies to saturation. Every failure path
        here returns an empty selection and logs; the turn proceeds either way.

        The query embedding is best-effort for the same reason one level down: without it
        the vector arm drops and the keyword and recency arms still rank (§11.5).
        """
        try:
            embedding = await self._embed(query) if self._embed is not None else None
        except Exception:
            logger.warning("Query embedding unavailable; ranking without it", exc_info=True)
            embedding = None

        try:
            ranked = await memory_service.retrieve(
                session,
                user_id,
                query=query,
                top_k=assembly.MEMORY_TOP_K,
                embedding=embedding,
            )
        except Exception:
            logger.warning("Memory unavailable for this turn; answering without it", exc_info=True)
            return ()
        return tuple(entry.content for entry in ranked)

    async def prepare(
        self,
        *,
        user: User,
        thread: Thread,
        content: str,
        university: str | None,
        major: str | None,
        parent: MessageRow | None,
        idempotency_key: str | None,
        alternative: bool = False,
    ) -> Prepared:
        """§7.2's durability ordering, then §8's assembly.

        The student's message and the empty assistant message are committed, and the
        `generations` row is opened, **before** anything expensive happens. The assistant
        message exists with `""` content, which is a turn that has not answered yet — a
        state the schema can hold honestly because §9.3 makes the column non-null rather
        than absent.
        """
        dial = user.reasoning_default
        effort = effort_for(Purpose.CHAT, dial)

        async with self._database.session() as session:
            user_message = await service.append(
                session, thread, role=MessageRole.USER, content=content, parent=parent
            )
            assistant_message = await service.append(
                session, thread, role=MessageRole.ASSISTANT, content="", parent=user_message
            )
            generation = await service.open_generation(
                session,
                user_id=user.id,
                message=assistant_message,
                purpose=Purpose.CHAT.value,
                reasoning_effort=effort.value,
                idempotency_key=idempotency_key,
            )
            generation_id = generation.id
            user_message_id = user_message.id
            assistant_message_id = assistant_message.id

        async with self._database.session() as session:
            path = await service.active_path(session, thread.id)
            history = [row for row in path if row.id != assistant_message_id]
            selected = await self.memories(session, user.id, content)

        try:
            assembled = assembly.assemble(
                language=language_of(user),
                profile=profile_of(user, university, major),
                memories=selected,
                # The current turn is passed separately and must not also appear in history.
                history_messages=wire_history(
                    [row for row in history if row.id != user_message_id]
                ),
                turn=assembly.Turn(content=content),
                budget=self._budget,
            )
        except assembly.ContextTooLargeError:
            await self._refuse(generation_id, assistant_message_id)
            raise

        async with self._database.session() as session:
            await self._record_assembly(session, generation_id, assembled)

        return Prepared(
            thread=thread,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            generation_id=generation_id,
            assembled=assembled,
            temperature=ALTERNATIVE_TEMPERATURE if alternative else None,
            dial=dial,
        )

    async def _refuse(self, generation_id: uuid.UUID, assistant_message_id: uuid.UUID) -> None:
        """Close out a turn §8.4 refused, leaving a record that says what happened.

        §7.2 persists the turn before any expensive work, so by the time assembly can
        refuse, three rows already exist. Left alone they would each lie in their own way:
        the generation would sit `queued` forever and a client reattaching to it would
        wait on a stream that never produces anything, and the empty assistant message
        would render as an answer that arrived blank. A hang with no explanation is the
        single sharpest complaint in this product category
        (`EULEN_COMPETITIVE_LANDSCAPE.md`), and §6 of `CLAUDE.md` turns it into a standing
        rule — so the refusal is recorded as a terminal state rather than an absence.

        **The student's own message is kept.** It is the one row here that is not Eulen's
        to discard: §7.2's ordering exists precisely so their words survive, and keeping
        it means §7.3's edit-forks-the-thread is already the retry — they trim the message
        in place and it answers. No new surface, no re-paste.

        Nothing is released, because nothing was ever taken: assembly runs before
        admission (§20.2), so no reservation and no debit exist at this point. That is why
        this is not `_fail`, whose log line reports a released reservation truthfully only
        for a turn that got as far as admission.
        """
        async with self._database.session() as session:
            generation = await session.get(Generation, generation_id)
            if generation is not None:
                generation.status = GenerationStatus.FAILED
                generation.error_code = ErrorCode.CONTEXT_TOO_LARGE.value
            message = await session.get(MessageRow, assistant_message_id)
            if message is not None:
                await service.soft_delete(session, message, now())
            await session.flush()
        logger.info(
            "Turn refused before admission; nothing was reserved",
            extra={"generation_id": str(generation_id)},
        )

    async def _record_assembly(
        self, session: AsyncSession, generation_id: uuid.UUID, assembled: assembly.Assembly
    ) -> None:
        """Record what §8.4 requires recorded on the generation row."""
        generation = await session.get(Generation, generation_id)
        if generation is None:  # pragma: no cover — written moments earlier
            return
        generation.estimated_input_tokens = assembled.estimated_tokens
        generation.context_hash = assembled.context_hash
        generation.dropped_history_messages = assembled.dropped_history_messages
        generation.dropped_memories = assembled.dropped_memories
        await session.flush()

    async def run(self, prepared: Prepared, subscription: Subscription) -> AsyncIterator[Event]:
        """Run the generation, mirroring every event (§7.5, §20.3).

        Each event is written to the Redis stream **before** it is yielded, so an event a
        client saw is always an event a reattachment can replay — the other order leaves a
        window in which a chunk was delivered and then lost.

        A provider failure is emitted as a typed error event and the generation is marked
        `failed`. The reservation has already been released by `MeteredInference` at that
        point (§20.5), so a student is charged for nothing.
        """
        record = TurnRecord()
        generation_id = str(prepared.generation_id)
        request = InferenceRequest(
            messages=prepared.assembled.messages,
            purpose=Purpose.CHAT,
            effort=effort_for(Purpose.CHAT, prepared.dial),
            temperature=prepared.temperature,
        )

        async def on_queued() -> None:
            await self._publish(generation_id, streaming.queued())

        try:
            async with self._metered.turn(
                subscription, action=MESSAGE_ACTION[prepared.dial]
            ) as metered:
                # Recorded before the first chunk, so the post-turn jobs can attribute
                # their auxiliary calls to this turn even if the process dies mid-stream
                # (§18.6, §9.4 rule 2).
                await self._begin(prepared.generation_id, metered.reservation.id)
                async for event in metered.stream(request, on_queued=on_queued):
                    for produced in translate(event, record):
                        yield await self._publish(generation_id, produced)
        except InferenceError as failure:
            # One symbol reaches both the durable column and the client, so the record and
            # what the student was told cannot drift apart. The exception's own type is
            # operational detail and travels in the log instead (§21.2, §26.3).
            await self._fail(prepared, ErrorCode.PROVIDER_UNAVAILABLE, cause=type(failure).__name__)
            yield await self._publish(
                generation_id, streaming.error(ErrorCode.PROVIDER_UNAVAILABLE.value)
            )
            return

        await self._finish(prepared, record)
        yield await self._publish(
            generation_id, streaming.done(message_id=str(prepared.assistant_message_id))
        )

    async def _publish(self, generation_id: str, event: Event) -> Event:
        return await self._stream.publish(generation_id, event)

    async def _begin(self, generation_id: uuid.UUID, reservation_id: uuid.UUID) -> None:
        """Mark the generation streaming and record what it was admitted against."""
        async with self._database.session() as session:
            generation = await session.get(Generation, generation_id)
            if generation is not None:
                generation.status = GenerationStatus.STREAMING
                generation.reservation_id = reservation_id
                await session.flush()

    async def _finish(self, prepared: Prepared, record: TurnRecord) -> None:
        """Persist the assembled answer and reconcile the estimate (§7.5, §8.7).

        §7.5: "On completion, assembled content is written to `messages`." That write is
        what makes the Redis stream a buffer rather than the record — a client that
        reattaches after the stream has expired reads the message instead.
        """
        async with self._database.session() as session:
            message = await session.get(MessageRow, prepared.assistant_message_id)
            if message is not None:
                message.content = record.answer
                message.reasoning_content = record.trace
            generation = await session.get(Generation, prepared.generation_id)
            if generation is not None:
                generation.status = GenerationStatus.COMPLETE
                generation.usage_input_tokens = record.usage_input
                generation.usage_cached_input_tokens = record.usage_cached
                generation.usage_output_tokens = record.usage_output
                generation.provider_request_id = record.provider_request_id
            await session.flush()

        # §8.7, on every generation: a drifting estimator silently corrupts both the
        # context budget and the credit model, so the comparison is not sampled.
        if record.usage_input or record.usage_cached:
            reconcile(
                estimated=prepared.assembled.estimated_tokens,
                actual=record.usage_input + record.usage_cached,
            )

    async def _fail(self, prepared: Prepared, code: ErrorCode, *, cause: str) -> None:
        """Record a generation that ended on a failure, after admission (§20.5, §26.3).

        **`code` is §26.3's typed vocabulary — the same code the client is told.** This
        column is read as a product-level outcome (§25.3's monitoring), so a Python class
        name would be wrong in three ways at once: it discloses an internal wherever the
        value is ever surfaced (§21.2), it changes meaning under an ordinary rename with
        nothing failing to say so, and it cannot be compared against the typed codes the
        rest of the column holds. The parameter is `ErrorCode` rather than `str` so that
        is enforced at the type level rather than remembered.

        `cause` is the operational detail that would otherwise be lost — which
        `InferenceError` it actually was. It belongs in the structured log, where a
        timeout and a credential failure need telling apart, and not in a column a student
        could one day read.
        """
        async with self._database.session() as session:
            generation = await session.get(Generation, prepared.generation_id)
            if generation is not None:
                generation.status = GenerationStatus.FAILED
                generation.error_code = code.value
                await session.flush()
        logger.info(
            "Generation failed; the reservation was released",
            extra={"generation_id": str(prepared.generation_id), "cause": cause},
        )

    async def cancel(self, generation_id: uuid.UUID) -> None:
        """§26.2's cancel. Idempotent, and never resurrects a finished generation."""
        async with self._database.session() as session:
            generation = await session.get(Generation, generation_id)
            if generation is None:
                return
            if generation.status in (GenerationStatus.QUEUED, GenerationStatus.STREAMING):
                generation.status = GenerationStatus.CANCELLED
                await session.flush()


def now() -> datetime:
    return datetime.now(UTC)
