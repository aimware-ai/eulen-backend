"""One chat turn, end to end (§7.2, §7.5, §8, §10, §11.5, §11.6, §18.5, §20).

**The order of operations is the architecture, and every step is here because a document
fixes its position:**

1. **Persist the student's message, then open the `generations` row — before any expensive
   work** (§7.2). If the expensive step fails or the process dies, the received input
   survives, and a client can reattach to a generation it has already been charged a
   reservation for.
2. **Refuse before reserving where region A and the turn will not fit** (§8.4). That check
   needs neither retrieval nor a model call, so it is the last thing `prepare` does and it
   costs a student nothing when it fires.
3. **Reserve credits before the work** (§18.5), through `MeteredInference`, which refuses
   with the typed, honest response §18.8 requires rather than a generic error.
4. **Classify the turn** (§10.2) — one structured call at `purpose = router`, inside the
   reservation, so `w_aux` pays for it (§18.3) and §20.2 admits it like every other request.
   Its `is_course_specific` reaches the client as §5.4's nudge signal, and only where the
   nudge is actually actionable.
5. **Walk the source hierarchy** (§10.1.1), recording what every rung said (§10.11).
6. **Retrieve memory, degrading rather than failing** (§11.6). A memory-store timeout
   answers the turn without memory; it never fails it.
7. **Assemble the context** (§8), which raises rather than shipping a truncated safety
   layer (§8.4).
8. **Stream**, mirroring every chunk to Redis so a dropped connection can resume (§7.5) —
   **except on a grounded turn, which buffers**; see below.
9. **Verify every citation** (§10.12) before the answer is released, regenerating once at
   platform cost on a violation and degrading to an uncited answer on a second.
10. **Persist the assembled answer** and reconcile the estimate against the provider's own
    token count (§8.7).
11. **Then, off the response path**, extract memory (§11.3) and title the thread (§18.3).

**Nothing after the answer may fail the answer.** Steps 1–10 are the turn; step 11 is
enqueued work, and a failure there costs a fact or a thread's name rather than a student
their turn. That split is §11.3's "never blocking the response" and §11.6's degradation
posture, applied to every post-turn job rather than only to memory.

**A grounded turn buffers its answer, and that is a real cost paid deliberately.** §7.5
streams every turn and §10.12 requires that a fabricated citation never reach a student.
Those cannot both hold while a grounded answer is released token by token, because
§10.12's remedy is to regenerate — and an answer already read cannot be regenerated. So
content deltas on a grounded turn are held until verification has run, and an ungrounded
turn streams exactly as it did before. What the student gets in exchange for the wait is
that every citation in the answer is true; what they get instead of an unexplained pause
is the `grounding` event (§7.5), because a silent stop is the sharpest complaint in this
product category.

**Retrieval failure is never turn failure** (§10.1.1). Every rung reports a capability
state, `error` is never presented as `empty` (§10.11), and a descent that found nothing
produces a turn that says so plainly (§10.12) rather than an error.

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

from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.errors import ErrorCode
from eulen.accounts.ledger import Purpose, TurnDimensions
from eulen.accounts.metering import MESSAGE_ACTION
from eulen.accounts.models import Language, ReasoningTemperature, Role, User
from eulen.accounts.subscriptions import Subscription
from eulen.chat import service, streaming
from eulen.chat.models import Generation, GenerationStatus, MessageCitation, MessageRole, Thread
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
from eulen.inference.metered import Attribution, MeteredInference
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningEffort, effort_for
from eulen.inference.tokens import reconcile
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import citations as citation_rules
from eulen.knowledge import corpus, events, passages, retrieval, routing
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.scope import Scope
from eulen.knowledge.silos import Silo
from eulen.knowledge.sources import SourceRequest
from eulen.memory import service as memory_service

logger = logging.getLogger(__name__)

ALTERNATIVE_TEMPERATURE: Final = 0.9
"""The sampling temperature an alternative response is generated at (§7.3).

**The backend varies sampling itself; no user-facing setting is involved, and none is
required** — §7.3 states that as a decision, so this is not a knob and appears in no
request body and no response. A first answer takes the provider's own default; an
alternative asks for a different one, which is the whole of what "alternative" means here.
"""

MAX_CITATION_ATTEMPTS: Final = 2
"""How many times an answer may be generated before citations are stripped (§10.12).

Two: the answer, and **one** corrective regeneration. §10.12 fixes the number — "the turn
is regenerated once with a corrective trailing instruction; a second violation degrades to
an explicitly uncited answer" — and the reason it is one rather than three is that the
regeneration is platform cost (§18.9 Group B). A retry budget a student does not pay for
is a retry budget that has to be bounded by something other than patience.
"""

EmbedFn = Callable[[str], Awaitable[list[float] | None]]
"""How the runner obtains a query embedding, or `None` where it cannot.

A callable rather than a client, so the turn path depends on the *capability* rather than
on the provider — and so §11.6's degradation has somewhere honest to land: a deployment
with no embedding model configured passes `None` and the vector arm simply does not rank.

**One embedding per turn, used twice.** The same vector ranks §11.5's memory selection and
§10.5's retrieval, because it is the same question in both cases; embedding it twice would
be two provider calls to ask one thing.
"""


@dataclass(slots=True)
class TurnRecord:
    """What one turn produced, for persistence and for the ledger."""

    content: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    usage_input: int = 0
    usage_cached: int = 0
    usage_output: int = 0
    usage_reasoning: int | None = None
    provider_request_id: str | None = None

    @property
    def answer(self) -> str:
        return "".join(self.content)

    @property
    def trace(self) -> str | None:
        return "".join(self.reasoning) or None


@dataclass(frozen=True, slots=True)
class Prepared:
    """A turn that has been persisted and is ready to run (§7.2).

    Carries the turn's *inputs* rather than its assembled context, because assembly now
    depends on retrieval and retrieval happens inside the reservation (§18.5): classifying
    and searching before a student has been admitted would be expensive work done ahead of
    the check that decides whether they may cause any.
    """

    thread: Thread
    user_message_id: uuid.UUID
    assistant_message_id: uuid.UUID
    generation_id: uuid.UUID
    language: Language
    profile: assembly.Profile
    history: tuple[WireMessage, ...]
    content: str
    memories: tuple[str, ...]
    embedding: tuple[float, ...] | None
    silo: Silo
    scope: Scope | None
    user_id: uuid.UUID
    temperature: float | None
    dial: ReasoningTemperature
    depth: int
    """This turn's 1-based position in its thread — §25.3's conversation-depth dimension.

    Counted from the student's own messages on the active path plus this one, rather than
    from the path's length: `system_note` rows are Eulen's interjections rather than turns
    (§5.6), an assistant row may still be empty while a turn is in flight (§7.2), and a
    branch (§7.3) makes the path shorter than the thread. Counting user messages is the
    one derivation that is right under all three.

    Carried on `Prepared` because the active path is already read here and reading it
    again inside the reservation would put a second query on the request path to learn
    something this function already knows.
    """

    shared: bool = False
    """Whether this turn is in a thread shared through a study group (§16.5).

    Its answer is read by every participant, so it draws on nothing private to the student
    asking: no memory is injected (`prepare`), and the personal-material rung reads the
    student's own uploads only where an explicit scope names one (`SourceRequest.shared`).
    The profile's university and major still steer retrieval, because they narrow *which*
    shared material ranks first rather than disclosing any of the student's own."""

    catalog: WireMessage | None = None
    """§15.3's stable skill catalog for this student, or `None` (Phase 10). Reserved
    in region A's own row rather than region B's, alongside the profile."""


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


def nudge_applies(decision: routing.RoutingDecision, profile: assembly.Profile) -> bool:
    """Whether §5.4's onboarding nudge is worth resurfacing on this turn (§10.2).

    Both halves are required, and each rules out a different wrong audience. **The turn has
    to be course-specific**, because a student asking a general academic question is not who
    the nudge is for. **The profile has to be missing the scope**, because a student who
    already told Eulen where they study has nothing to be asked. Emitting it without either
    condition would turn an optional, non-blocking profile (§4.6.2) into a recurring prompt,
    which is the failure the decision to make onboarding optional exists to prevent.

    Only the two fields §10.5's silo boost actually reads are consulted — a nudge about a
    field that changes no retrieval would be asking for data to no end.
    """
    if not decision.is_course_specific:
        return False
    return profile.university is None or profile.major is None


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
        record.usage_reasoning = event.usage.reasoning_tokens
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
        knowledge: KnowledgeRuntime,
        context_budget: int,
        attachment_byte_budget: int,
        embed: EmbedFn | None = None,
    ) -> None:
        self._database = database
        self._metered = metered
        self._stream = stream
        self._knowledge = knowledge
        self._budget = context_budget
        self._attachment_budget = attachment_byte_budget
        self._embed = embed

    def effort(self, dial: ReasoningTemperature) -> ReasoningEffort:
        """The wire effort this runner sends for a chat turn (§9.5, §32.34).

        One method rather than three identical calls, because three call sites — the
        `generations` row `prepare` writes, the generation itself, and §10.12's corrective
        regeneration — must agree on what was sent, and a recorded effort that differs from
        the effort on the wire is a row that lies about the turn it describes.

        It is also the seam the reasoning-effort experiment drives
        (`tools/thinking_effort.py`, `eval/thinking/`): an arm pins the effort here and
        every other step of the turn stays the production one, exactly as
        `tools/gold_answers.py`'s recorder overrides `ground` and `assemble`.
        """
        return effort_for(Purpose.CHAT, dial)

    # ------------------------------------------------------------------ preparation ---

    async def embedding_for(self, query: str) -> tuple[float, ...] | None:
        """The turn's one query vector, or `None` (§11.5, §11.6, §10.5).

        Best-effort by design and at both call sites: without it §11.5's memory ranking
        keeps its keyword and recency arms and §10.5's retrieval keeps its lexical arm.
        Degradation, not a disabled layer.
        """
        if self._embed is None:
            return None
        try:
            vector = await self._embed(query)
        except Exception:
            logger.warning("Query embedding unavailable; ranking without it", exc_info=True)
            return None
        return tuple(vector) if vector is not None else None

    async def memories(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        query: str,
        embedding: Sequence[float] | None,
    ) -> tuple[str, ...]:
        """The turn's bounded memory selection, or nothing (§11.5, §11.6).

        **Degrades, never fails.** §11.6 is explicit that a memory-store timeout degrades
        the turn to "answer without injected memory" rather than failing it — the same
        "queue, never hard-fail" instinct §20 applies to saturation. Every failure path
        here returns an empty selection and logs; the turn proceeds either way.
        """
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
        at_tip: bool = False,
        alternative: bool = False,
        scope: Scope | None = None,
        catalog: WireMessage | None = None,
        content_prefix: str | None = None,
    ) -> Prepared:
        """§7.2's durability ordering, then §8.4's floor check.

        The student's message and the empty assistant message are committed, and the
        `generations` row is opened, **before** anything expensive happens. The assistant
        message exists with `""` content, which is a turn that has not answered yet — a
        state the schema can hold honestly because §9.3 makes the column non-null rather
        than absent.

        **The append and the read of the history happen under the thread's lock**
        (`service.hold`). `at_tip` asks for a new turn — the parent is the active path's
        last message *as it stands once the lock is held*, and `parent` is ignored — while
        an edit or an alternative passes the `parent` it stands beneath. Either way the
        history is read before the lock is released, so in a shared thread another
        participant's turn can neither land beneath the same parent nor slip into this
        turn's history ahead of it.

        `user` is the **acting** participant, never assumed to be the thread's creator: it
        is who authored both messages, who is metered (§16.5's no pooling), and whose
        memory — in a private thread only — is read.

        **Assembly itself has moved into `run`**, because it now depends on retrieval and
        retrieval is expensive work that §18.5 puts behind the reservation. What stays here
        is the one part of §8.4 that depends on neither: region A plus the current turn.
        Nothing that happens later can make those fit, so refusing here is refusing at the
        first moment the answer is knowable — and it is refusing before a student has been
        charged for anything.

        **`catalog` and `content_prefix` are already-resolved, generic inputs** (Phase 10).
        This module knows nothing about skills as a concept — the caller (`chat/router.py`)
        resolves whatever produced them; what is guaranteed here is only where each lands.
        `catalog` sits in region A's own row, stable and never evictable, exactly beside the
        profile (§8.2, §15.3). `content_prefix`, where given, is folded into the turn's own
        model-facing content — never into what is stored — so a skill invocation reads as
        the student's own words prefaced by an instruction, which is what "architecturally
        identical to the student typing it directly" (§15.2, §32.50) means taken literally:
        no new message, no new region, nothing the tool-selection function could ever see.
        """
        dial = user.reasoning_default
        effort = self.effort(dial)
        shared = thread.shared_thread_id is not None

        async with self._database.session() as session:
            await service.hold(session, thread.id)
            if at_tip:
                parent = service.tip(await service.active_path(session, thread.id))
            user_message = await service.append(
                session,
                thread,
                role=MessageRole.USER,
                content=content,
                parent=parent,
                author=user.id,
            )
            assistant_message = await service.append(
                session,
                thread,
                role=MessageRole.ASSISTANT,
                content="",
                parent=user_message,
                author=user.id,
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
            path = await service.active_path(session, thread.id)
            history = [row for row in path if row.id not in (assistant_message_id, user_message_id)]
            depth = sum(1 for row in history if row.role is MessageRole.USER) + 1

        embedding = await self.embedding_for(content)
        effective_content = f"{content_prefix}\n\n{content}" if content_prefix else content

        selected: tuple[str, ...] = ()
        if not shared:
            async with self._database.session() as session:
                selected = await self.memories(session, user.id, content, embedding)

        language = language_of(user)
        try:
            assembly.ensure_floor_fits(
                language=language,
                turn=assembly.Turn(content=effective_content),
                budget=self._budget,
            )
        except assembly.ContextTooLargeError:
            await self._refuse(generation_id, assistant_message_id)
            raise

        return Prepared(
            thread=thread,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            generation_id=generation_id,
            language=language,
            profile=profile_of(user, university, major),
            history=wire_history(history),
            content=effective_content,
            memories=selected,
            embedding=embedding,
            silo=Silo(university_id=user.university_id, major_id=user.major_id),
            scope=scope,
            user_id=user.id,
            temperature=ALTERNATIVE_TEMPERATURE if alternative else None,
            dial=dial,
            depth=depth,
            shared=shared,
            catalog=catalog,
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

        Nothing is released, because nothing was ever taken: the floor check runs before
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

    # --------------------------------------------------------- routing and retrieval ---

    async def classify(
        self,
        metered: MeteredTurn,
        prepared: Prepared,
        subscription: Subscription,
        on_queued: Callable[[], Awaitable[None]],
    ) -> routing.RoutingDecision:
        """§10.2's one classification, inside the reservation that pays for it.

        The escalation clause is sent only where the tier can act on it (§12.4) — for an
        Idle student the second threshold is moot regardless of what the turn needs, and
        asking for a score nothing can use is the one avoidable cost on the busiest call in
        the product.
        """
        registered = sorted(self._knowledge.registry.kinds(), key=lambda kind: kind.value)
        access = entitlements_for(subscription).deep_research
        return await self._knowledge.router.classify(
            metered,
            # §9.4 rule 1: the unchanged system prompt and history, plus the message being
            # classified. Region B is deliberately absent — it does not exist yet, because
            # what goes in it is what this call is about to decide.
            replay=(
                region_a(prepared.language),
                *prepared.history,
                WireMessage.user(prepared.content),
            ),
            registered=registered,
            escalation=routing.escalation_applies(access),
            thread_id=str(prepared.thread.id),
            content=prepared.content,
            on_queued=on_queued,
        )

    async def ground(
        self, prepared: Prepared, decision: routing.RoutingDecision
    ) -> retrieval.Grounding:
        """Walk §10.1.1's hierarchy, or don't (§10.2, §10.11).

        A turn the classifier said needs no retrieval walks nothing and records nothing —
        an ordinary conversational exchange has no rungs to report on, and five
        `not_checked` rows about a decision nobody acted on would make §25.3's distribution
        mostly noise about greetings.
        """
        if not decision.needs_retrieval:
            return retrieval.Grounding(needed=False)
        request = SourceRequest(
            query=prepared.content,
            hint=decision.scope_hint,
            language=decision.detected_language or prepared.language.value,
            translated_terms=(
                *decision.retrieval_phrases,
                *decision.retrieval_terms,
            ),
            embedding=prepared.embedding,
            wanted=self._knowledge.top_k,
            deadline_seconds=self._knowledge.descent_seconds,
            university_id=prepared.silo.university_id,
            major_id=prepared.silo.major_id,
            user_id=prepared.user_id,
            scope=prepared.scope,
            shared=prepared.shared,
        )
        return await retrieval.descend(
            self._knowledge.registry,
            request=request,
            budget=self._knowledge.budget(),
            eligible=decision.sources or None,
            top_k=self._knowledge.top_k,
        )

    def assemble(self, prepared: Prepared, grounding: retrieval.Grounding) -> assembly.Assembly:
        """§8's three regions, with §10's passages at priority 4.

        Cannot raise: `prepare` has already proved that region A plus the current turn fit,
        and everything this adds — the profile, the passages, memory, history — is
        evictable beneath them. That is not an assumption about the inputs; it is §8.4's
        priority order, which is why the floor check is the only one that can refuse.
        """
        states = grounding.states()

        def render(count: int) -> str | None:
            return passages.block(grounding.passages[:count], states)

        return assembly.assemble(
            language=prepared.language,
            profile=prepared.profile,
            memories=prepared.memories,
            history_messages=prepared.history,
            turn=assembly.Turn(content=prepared.content),
            budget=self._budget,
            grounding=render if grounding.needed else None,
            passage_count=len(grounding.passages),
            catalog=prepared.catalog,
        )

    # ------------------------------------------------------------------- the answer ---

    async def run(self, prepared: Prepared, subscription: Subscription) -> AsyncIterator[Event]:
        """Run the generation, mirroring every event (§7.5, §10.12, §20.3).

        Each released event is written to the Redis stream **before** it is yielded, so an
        event a client saw is always an event a reattachment can replay — the other order
        leaves a window in which a chunk was delivered and then lost.

        **A grounded turn's content deltas are not released as they arrive.** They are
        neither yielded nor mirrored, because §10.12's remedy for a fabricated citation is
        to regenerate, and a chunk already written to the reattachment buffer is a chunk a
        second client can still read. See this module's docstring for the trade.

        A provider failure is emitted as a typed error event and the generation is marked
        `failed`. The reservation has already been released by `MeteredInference` at that
        point (§20.5), so a student is charged for nothing.
        """
        record = TurnRecord()
        generation_id = str(prepared.generation_id)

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

                decision = await self.classify(metered, prepared, subscription, on_queued)
                grounding = await self.ground(prepared, decision)
                assembled = self.assemble(prepared, grounding)
                await self._record_preflight(prepared, assembled, grounding, decision)

                # Set once retrieval has run, because the passage count is not knowable
                # before it and every call this turn makes -- the router above included --
                # is labelled from here when the turn settles (§25.3).
                metered.dimensions = TurnDimensions(
                    thread_depth=prepared.depth,
                    language=prepared.language.value,
                    passage_count=len(grounding.passages),
                )

                if nudge_applies(decision, prepared.profile):
                    yield await self._publish(generation_id, streaming.course_context_missing())
                if grounding.is_grounded:
                    yield await self._publish(
                        generation_id,
                        streaming.grounding(passage_count=len(grounding.passages)),
                    )

                request = InferenceRequest(
                    messages=assembled.messages,
                    purpose=Purpose.CHAT,
                    effort=self.effort(prepared.dial),
                    temperature=prepared.temperature,
                )
                held = grounding.is_grounded
                async for event in metered.stream(request, on_queued=on_queued):
                    for produced in translate(event, record):
                        if held and produced.kind is streaming.EventKind.DELTA:
                            continue
                        yield await self._publish(generation_id, produced)

                if held:
                    answer, verified = await self._enforce(
                        metered, prepared, assembled, grounding, record.answer
                    )
                    record.content = [answer]
                    await self._record_citations(prepared, verified)
                    yield await self._publish(generation_id, streaming.delta(answer))

                # Inside the block, so a persistence failure releases the reservation
                # rather than charging for an answer no thread can read — and so
                # `assembled` is read where it is provably bound.
                await self._finish(prepared, record, assembled)
        except InferenceError as failure:
            # One symbol reaches both the durable column and the client, so the record and
            # what the student was told cannot drift apart. The exception's own type is
            # operational detail and travels in the log instead (§21.2, §26.3).
            await self._fail(prepared, ErrorCode.PROVIDER_UNAVAILABLE, cause=type(failure).__name__)
            yield await self._publish(
                generation_id, streaming.error(ErrorCode.PROVIDER_UNAVAILABLE.value)
            )
            return

        yield await self._publish(
            generation_id, streaming.done(message_id=str(prepared.assistant_message_id))
        )

    async def _enforce(
        self,
        metered: MeteredTurn,
        prepared: Prepared,
        assembled: assembly.Assembly,
        grounding: retrieval.Grounding,
        answer: str,
    ) -> tuple[str, tuple[citation_rules.Citation, ...]]:
        """§10.12's guarantee: verify, regenerate once, then degrade.

        Returns the answer as the student will see it and every citation that was checked
        — verified or not. **Both halves matter.** The answer has had its failed citations
        stripped, because a fabricated citation must never reach a student; the citation
        list keeps the failures, because §25.3 monitors the verification failure rate and a
        record of only successes would report zero forever.

        The regeneration is **platform cost** (§18.9 Group B): it is Eulen's own error
        rather than the student's request, so it takes `Attribution.PLATFORM`, moves no
        bucket, and reaches §25.2's stream with no student attached.
        """
        checked: tuple[citation_rules.Citation, ...] = ()
        current = answer
        for attempt in range(1, MAX_CITATION_ATTEMPTS + 1):
            verification = await self._verify(current, grounding)
            citation_rules.log_outcome(verification, attempt=attempt)
            checked = verification.citations
            if verification.passed:
                return current, checked
            if attempt == MAX_CITATION_ATTEMPTS:
                break
            corrected = await self._regenerate(metered, prepared, assembled, current)
            if corrected is None:
                break
            current = corrected

        # §10.12's terminal degradation: an explicitly uncited answer, never a fabricated
        # citation. Every marker goes, including the ones that verified — an answer whose
        # numbering has holes in it reads as though sources were withheld, and the honest
        # statement is that this answer is not grounded rather than partly so.
        logger.warning(
            "Citations did not verify after the corrective regeneration; "
            "the answer is released uncited",
            extra={"generation_id": str(prepared.generation_id)},
        )
        return citation_rules.strip_all(current), checked

    async def _verify(
        self, answer: str, grounding: retrieval.Grounding
    ) -> citation_rules.Verification:
        """Check every quoted span against the corpus (§10.12).

        Against the corpus rather than against the passages that were assembled, because a
        citation asserts something about a *document* — a student can click through to page
        14 — and checking against the string put in front of the model would only prove the
        model copied it.
        """
        cited = tuple(passage.chunk_id for passage in grounding.passages)
        async with self._database.session() as session:
            chunks = await corpus.chunk_texts(session, cited)
        return citation_rules.verify(answer, grounding.passages, chunks)

    async def _regenerate(
        self,
        metered: MeteredTurn,
        prepared: Prepared,
        assembled: assembly.Assembly,
        answer: str,
    ) -> str | None:
        """§10.12's single corrective regeneration, at platform cost (§18.9 Group B).

        The failed answer and the correction are **appended** to the same assembled
        context (§9.4, §32.32), so the system prompt, region B and the whole conversation
        in front of them are read from the provider's cache — a regeneration re-pays for
        its own output and for nothing else.

        Returns `None` where the provider did not answer. A failed regeneration is not a
        failed turn: the first answer still exists, and §10.12's terminal state — an
        explicitly uncited answer — is a better outcome than an error for a student who
        asked a question that was, in fact, answered.
        """
        request = InferenceRequest(
            messages=(
                *assembled.messages,
                WireMessage.assistant(answer),
                WireMessage.user(citation_rules.CORRECTIVE_INSTRUCTION),
            ),
            purpose=Purpose.CHAT,
            effort=self.effort(prepared.dial),
            temperature=prepared.temperature,
        )
        try:
            completion = await metered.complete(request, attribution=Attribution.PLATFORM)
        except InferenceError:
            logger.warning(
                "Corrective regeneration failed; degrading to an uncited answer",
                exc_info=True,
                extra={"generation_id": str(prepared.generation_id)},
            )
            return None
        return completion.message.content

    # ------------------------------------------------------------------ persistence ---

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

    async def _record_preflight(
        self,
        prepared: Prepared,
        assembled: assembly.Assembly,
        grounding: retrieval.Grounding,
        decision: routing.RoutingDecision,
    ) -> None:
        """Everything the turn knows before the first token (§8.4, §10.11, §7.8).

        One session for three writes, because they belong to one moment and a reader
        investigating a turn wants them to agree: what the assembler decided, what the
        hierarchy said, and what language the student wrote in.

        **The telemetry write cannot fail the turn** (`events.record_safely`). The answer
        has not been generated yet, but the reservation has been taken and the student is
        waiting; a `retrieval_events` insert that raised would turn a measurement into an
        outage.
        """
        async with self._database.session() as session:
            generation = await session.get(Generation, prepared.generation_id)
            if generation is not None:
                generation.estimated_input_tokens = assembled.estimated_tokens
                generation.context_hash = assembled.context_hash
                generation.dropped_history_messages = assembled.dropped_history_messages
                generation.dropped_memories = assembled.dropped_memories
                generation.dropped_passages = assembled.dropped_passages
            message = await session.get(MessageRow, prepared.user_message_id)
            if message is not None and decision.detected_language:
                message.detected_language = decision.detected_language
            await session.flush()
            await events.record_safely(session, prepared.generation_id, grounding.consultation)

    async def _record_citations(
        self, prepared: Prepared, checked: Sequence[citation_rules.Citation]
    ) -> None:
        """Persist every span that was checked, verified or not (§10.12, §25.3).

        A row for a failure too — see `_enforce`. `char_start` and `char_end` carry the
        `(-1, -1)` sentinel for an unverified span, because a failed citation has no
        position inside the chunk and a fabricated zero would read as the first character
        of it.
        """
        if not checked:
            return
        async with self._database.session() as session:
            for citation in checked:
                if citation.chunk_id is None:
                    # The answer cited a number that was in no passage. There is no chunk
                    # to reference, so there is no row to write — the failure is counted in
                    # the log line `_enforce` already emitted, and a citation row with a
                    # null chunk would be a row nothing could render or verify later.
                    continue
                session.add(
                    MessageCitation(
                        message_id=prepared.assistant_message_id,
                        chunk_id=citation.chunk_id,
                        quote=citation.quote,
                        char_start=citation.char_start,
                        char_end=citation.char_end,
                        page=citation.page,
                        verified=citation.verified,
                    )
                )
            await session.flush()

    async def _finish(
        self, prepared: Prepared, record: TurnRecord, assembled: assembly.Assembly
    ) -> None:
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
                generation.usage_reasoning_tokens = record.usage_reasoning
                generation.provider_request_id = record.provider_request_id
            await session.flush()

        # §8.7, on every generation: a drifting estimator silently corrupts both the
        # context budget and the credit model, so the comparison is not sampled.
        if record.usage_input or record.usage_cached:
            reconcile(
                estimated=assembled.estimated_tokens,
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
