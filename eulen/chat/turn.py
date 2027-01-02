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
3. **Admit the turn before the work** (§18.5), through `MeteredInference`, which refuses
   with the typed, honest response §18.8 requires rather than a generic error.
4. **Classify the turn** (§10.2) — one structured call at `purpose = router`, inside the
   metered turn, charged to it at what it cost (§18.3) and admitted by §20.2 like every other
   request.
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

**An alternative response is a fresh generation of the same request** (§7.3): sampled at the
provider's default, it differs from the first answer without any setting, the student's or the
backend's.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, cast

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue
from eulen.accounts import exams as exam_dates
from eulen.accounts.capabilities import usage_snapshot
from eulen.accounts.catalogue import CourseContext, Grading
from eulen.accounts.credits import CallClearance, CreditService
from eulen.accounts.entitlements import DeepResearchAccess, entitlements_for, permitted_level
from eulen.accounts.errors import ErrorCode
from eulen.accounts.ledger import ModelCall, Purpose, Reservation, TurnDimensions
from eulen.accounts.metering import AbsorbedCause, Action, FailureCause
from eulen.accounts.models import Language, Role, User
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import (
    attachment_context,
    compaction,
    recall,
    script_guard,
    service,
    streaming,
    workspace_reads,
)
from eulen.chat import work as work_record
from eulen.chat.models import Generation, GenerationStatus, MessageRole, Thread
from eulen.chat.models import Message as MessageRow
from eulen.chat.service import wire_history
from eulen.chat.streaming import Event, GenerationStream
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.inference import audience, caller, campus, guide
from eulen.inference import context as assembly
from eulen.inference.client import (
    ContentDelta,
    Finished,
    InferenceError,
    InferenceRequest,
    ReasoningDelta,
    StreamEvent,
    UsageReported,
    answer_of,
    failure_facts,
    failure_of,
    truncated,
)
from eulen.inference.metered import MeteredInference, call_bound
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import effort_for
from eulen.inference.runtime import embedding_attempts
from eulen.inference.tokens import count_text, reconcile
from eulen.inference.wire import Attachment as WireAttachment
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import citations as citation_rules
from eulen.knowledge import corpus, events, passages, retraction, retrieval, routing
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.silos import Silo
from eulen.knowledge.sources import SourceKind, SourceRequest
from eulen.memory import service as memory_service
from eulen.services import skills as skill_library
from eulen.services.diagrams import inline_diagrams
from eulen.services.skills import Skill

logger = logging.getLogger(__name__)

MAX_CITATION_ATTEMPTS: Final = 2
"""How many times an answer may be generated before citations are stripped (§10.12).

Two: the answer, and **one** corrective regeneration. §10.12 fixes the number — "the turn
is regenerated once with a corrective trailing instruction; a second violation degrades to
an explicitly uncited answer" — and the reason it is one rather than three is that the
regeneration is platform cost (§18.9 Group B). A retry budget a student does not pay for
is a retry budget that has to be bounded by something other than patience.
"""

EmbedFn = Callable[[str], Awaitable[Embedded]]
"""How the runner obtains a query embedding, and what the embedding cost.

A callable rather than a client, so the turn path depends on the *capability* rather than
on the provider — and so §11.6's degradation has somewhere honest to land: a deployment
with no embedding model configured passes `None` and the vector arm simply does not rank.
Whatever it returns, the calls it made are the student's cost and are charged to the turn
(§18.9).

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
    skills: list[str] = field(default_factory=list)
    """The skills the answer followed, by identifier, once the router has spoken (§15.6). Written
    onto the answer's message, which is what the next turn's router is told about."""

    finish_reason: str | None = None
    """The provider's own terminal reason for the generation (§9.3).

    Read once, at `_finish`, to decide whether the turn ended on its own terms or ran out of
    room (§18.5). Before this the value was discarded here, which is why a turn cut off at
    the output bound and a turn the model chose to end were the same row — and why the
    `low`-arm turn in `eval/thinking/runs/primary.jsonl` that reported 17,007 tokens against
    a 16,000 bound left nothing behind to say which had happened.
    """

    @property
    def answer(self) -> str:
        return "".join(self.content)

    @property
    def trace(self) -> str | None:
        return "".join(self.reasoning) or None


def referenced_memories(prepared: Prepared, assembled: assembly.Assembly | None) -> list[uuid.UUID]:
    """The facts an answer names as ones it drew on (`EULEN_UX_BLUEPRINT.md` §6.6, §9.4).

    A fact is named only if it was **in the answer's context** — selected, and not trimmed off
    region B's end by the assembler (`Assembly.dropped_memories`, which trims from the end) —
    **and its question touched it** (`RankedMemory.matched`). A turn that never assembled sent
    the model no memory at all, so it names none. Order is the selection's: standing facts, then
    by rank.
    """
    if assembled is None:
        return []
    kept = len(prepared.memory_selection) - assembled.dropped_memories
    return [entry.id for entry in prepared.memory_selection[: max(kept, 0)] if entry.matched]


@dataclass(slots=True)
class Marks:
    """When each phase of one turn happened, for the generation row (§25.3).

    A companion to `TurnRecord` rather than fields on it: the record is what the turn
    *produced* and is handed to persistence whole, while these are eight instants read once.
    Keeping them apart also keeps a clock out of `translate`, which runs per provider event.

    Every field is `None` until its phase is reached, and `None` is a real value rather than
    a zero — `chat/models.py` records what each mark means and why a turn that failed before
    a phase must not read as having taken no time.
    """

    queued_at: datetime | None = None
    classified_at: datetime | None = None
    retrieved_at: datetime | None = None
    generation_started_at: datetime | None = None
    admitted_at: datetime | None = None
    first_reasoning_at: datetime | None = None
    first_content_at: datetime | None = None
    finished_at: datetime | None = None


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
    guidance: str | None
    """What a good answer to this message is for this person (`audience.guidance`), and what they
    recently got wrong where it is about an exam (`workspace_reads.practice_block`)."""

    history: tuple[WireMessage, ...]
    words: str
    """The message as the person wrote it: what the turn is judged, searched and recalled by."""

    content: str
    """The message as the model is shown it: `words`, marked in a shared thread with who sent it
    (`assembly.attributed`). The mark is for the model alone. It is not something they wrote, and
    it is their name."""

    memories: tuple[str, ...]
    embedding: tuple[float, ...] | None
    silo: Silo
    scope: Scope | None
    campus: str | None
    """What the university publishes that bears on this message (`campus.told`)."""

    place: str | None
    """The university the message asks about, for the web search (`SourceRequest.place`)."""

    course_terms: str | None
    """The names and code of the course the turn is about, or `None` (`CourseContext.terms`)."""

    user_id: uuid.UUID
    dial: str
    """The reasoning level the student's turn is sent at — their stored
    level, resolved against the levels the served model offers (`ReasoningLevels.resolve`)."""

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

    attachments: tuple[WireAttachment, ...] = ()
    """The files this turn's own message carries, as the model will see them (§7.7). Rendered
    after the student's words, inside the message, and displaced oldest-first against the byte
    budget like every earlier message's (`wire.displaced_attachments`)."""

    shared: bool = False
    """Whether this turn is in a thread shared through a study group (§16.5).

    Its answer is read by every participant, so it draws on nothing private to the student
    asking: no memory is injected (`prepare`), and the personal-material rung reads the
    student's own uploads only where an explicit scope names one (`SourceRequest.shared`).
    The profile's university and major still steer retrieval, because they narrow *which*
    shared material ranks first rather than disclosing any of the student's own."""

    skills: tuple[Skill, ...] = ()
    """The skills the student attached to this message (§15.6). The router may add one for a
    category left empty; it never replaces one of these (`services.skills.combine`)."""

    previous_skills: tuple[Skill, ...] = ()
    """The skills the answer before this message followed, which the router is told about so a
    student working in one style is not made to ask for it again (§15.6). Empty at a thread's
    first turn and after an answer that followed none."""

    situation: assembly.Situation | None = None
    """Where the turn is happening beyond who is asking (§16.5.1, §7.9): the group and its
    participants in a shared thread, and who redirected the answer this turn replaces."""

    embedding_calls: tuple[ModelCall, ...] = ()
    """The query embedding's calls, where no action existed yet to charge them to when they
    were made — `prepare`'s callers, which admit the turn inside `run`. `run` charges them to
    the turn as soon as it is admitted. Empty for a conductor-run turn, which was admitted
    first and charged at once (`compose`). §8.6's compaction is not among them: it is made
    inside the metered turn (`_compact`)."""

    memory_selection: tuple[memory_service.RankedMemory, ...] = ()
    """The facts behind `memories`, in the same order: which they are and whether each shares a
    word with the student's message (`RankedMemory.matched`). `_finish` records on the answer the
    matched ones the assembler kept — the facts the answer was written with that its question
    touched — which a client names under the answer (`MessageResponse.memories`)."""

    moment: assembly.Moment | None = None
    """The instant this turn is happening, in the student's own zone (§14.2, §8.2).

    Built in `compose` from `users.timezone` and read by the assembler, which emits it at the
    tail. `None` where the caller runs turns without an account behind them, which is what
    the evaluation harnesses do — and which is why the assembler treats its absence as
    "nothing to say" rather than as an error."""

    summary: str | None = None
    """§8.6's compaction summary standing in for this thread's older spans, or `None`.

    A summary already cached for this turn's own lineage, from `_compaction_plan`. It leads
    the history it replaces (`assembly.history`), and `summarised_prefix` says how much.
    """

    summarised_prefix: int = 0
    """How many of `history`'s leading messages `summary` stands in for (§8.6).

    An index rather than a copy of the trimmed list, so the full history stays available for
    the compaction call itself — which replays exactly the part the summary is to replace.
    """

    compaction: compaction.Pending | None = None
    """A compaction this turn is to make before it answers, or `None` (§8.6).

    Decided while composing — where the thread's rows and their sequences are in hand, and
    where the cache can be asked what a previous turn already summarised — and *made* inside
    the metered turn, because it is a provider call charged to this turn (§18.6, §9.4).
    """

    recalled: str | None = None
    """The original words this message needs from the span `summary` stands in for — or, on a
    conversation's opening, from the student's earlier conversations — or `None` (`_recalled`).
    Chosen once the turn has been classified, so it is `run` that sets it."""

    answers: tuple[uuid.UUID, ...] = ()
    """This conversation's latest answers, newest first, at most `recall.CITED_ANSWERS`: where a
    turn looks for evidence already cited that its message needs again (`_cited`)."""

    parent_message_id: uuid.UUID | None = None
    """The message this turn's own stands beneath, or `None` where it opens the conversation: the
    same words beneath the same message are classified once (`routing.cache_key`)."""

    work: str | None = None
    """The conversation's work record as this turn reads it (`chat.work.render`), or `None` where
    the thread has none on this turn's lineage or its record holds no piece of work (§8.6.1).

    Read once, while composing, from the newest version covering a message of this lineage — a
    fork never reads a record of a branch it does not have — and rendered with the turn's guidance
    — what other surfaces delivered into the thread reaches it as evidence, being answers in the
    thread like any other."""


@dataclass(frozen=True, slots=True)
class Opened:
    """The rows a turn's start wrote (§7.2): what `compose` reads the rest from."""

    user_message_id: uuid.UUID
    assistant_message_id: uuid.UUID
    generation_id: uuid.UUID


class Interrupt:
    """A request, from outside a running turn, that it stop (§7.9).

    Set by whoever watches for a student's Stop or Steer — `chat/conductor.py`, on the
    worker running the turn — and raced against every wait inside `run`, so a turn stops
    within moments of being asked however long the provider takes to answer.
    """

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self.by: uuid.UUID | None = None

    @property
    def requested(self) -> bool:
        return self._event.is_set()

    def request(self, by: uuid.UUID) -> None:
        if not self._event.is_set():
            self.by = by
            self._event.set()

    async def wait(self) -> None:
        await self._event.wait()


class TurnSupersededError(RuntimeError):
    """Another finaliser closed this generation first — the stalled-turn sweeper, having
    given up on a worker it could not hear from. The reservation is already released and
    the client already told; this attempt's result is discarded rather than written over
    the record the student was shown."""


class _StoppedError(Exception):
    """Internal: the turn's `Interrupt` fired. Never escapes `run`."""


def language_of(user: User) -> Language:
    """The interface language region A's clause is chosen by (§22.2)."""
    return user.preferred_language


async def course_of(
    session: AsyncSession, scope: Scope | None, thread: Thread, user: User
) -> CourseContext | None:
    """The catalogue course a turn is about — the course its scope names, or else the one its
    conversation is filed under — or `None`, as for anyone Courses are not for (§5.5)."""
    course_id = (scope.course_id if scope is not None else None) or thread.course_id
    if course_id is None or not catalogue.open_to(user):
        return None
    return await catalogue.context_of(
        session, course_id, arabic=user.preferred_language is Language.AR
    )


@dataclass(frozen=True, slots=True)
class About:
    """What one message is about, as far as the catalogue and the person's role know."""

    course: CourseContext | None = None
    mentioned: tuple[str, ...] = ()
    grading: Grading | None = None
    purposes: frozenset[audience.Purpose] = frozenset()
    exams: tuple[exam_dates.SavedExam, ...] = ()
    """The exam dates they saved that bear on it, soonest first (§32.130)."""


def profile_of(
    user: User,
    university: str | None,
    major: str | None,
    about: About,
    *,
    at: datetime,
) -> assembly.Profile:
    """§8.3's user-specific prompt inputs, assembled from the account (§32.30).

    Deterministic and absence-tolerant: a person who entered nothing produces no region B rather
    than an empty one. `about` is what this message adds: the course the conversation is about,
    the courses it names, how their university marks where it asks about marks, and the exam dates
    they saved that bear on it, counted from `at`.
    """
    told = audience.audience_from(user, university, major)
    return assembly.Profile(
        display_name=user.display_name,
        audience=told,
        residence=user.residence,
        course=(
            audience.course_lines(
                about.course, told.role, arabic=user.preferred_language is Language.AR
            )
            if about.course is not None
            else ()
        ),
        mentioned=about.mentioned,
        grading=(
            audience.grading_line(about.grading, university)
            if about.grading is not None and university is not None
            else None
        ),
        exams=audience.exam_line(
            about.exams, told.role, now=at, arabic=user.preferred_language is Language.AR
        ),
    )


async def about_of(
    session: AsyncSession,
    user: User,
    message: str,
    *,
    previous: str | None,
    course: CourseContext | None,
    shared: bool,
    at: datetime,
) -> About:
    """What `message` is about: read by rules from its own words and the one before it.

    The courses it names are looked for only where the conversation is not already about one, and
    the marking scale only where it is about marks: each is there on the turn it bears on.
    """
    purposes = audience.purposes_of(message, previous)
    mentioned = (
        await catalogue.mentioned(
            session, user, message, arabic=user.preferred_language is Language.AR
        )
        if course is None
        else ()
    )
    return About(
        course=course,
        mentioned=mentioned,
        exams=(
            await exams_for(
                session,
                user,
                course=course,
                mentioned=mentioned,
                every=audience.plans_study(message)
                or (course is None and not mentioned and audience.Purpose.EXAM in purposes),
                at=at,
            )
            if not shared
            else ()
        ),
        grading=(
            await catalogue.grading_of(session, user.university_id)
            if audience.Purpose.MARKS in purposes and catalogue.open_to(user)
            else None
        ),
        purposes=purposes,
    )


@dataclass(frozen=True, slots=True)
class Published:
    """What the universities a message asks about publish on it."""

    place: str
    """Which they are, by name."""

    told: str | None


MAX_UNIVERSITIES: Final = 2
"""How many universities one answer is told of: enough to compare two."""


async def campus_of(
    session: AsyncSession, user: User, message: str, *, previous: str | None, at: assembly.Moment
) -> Published | None:
    """What a university publishes on what `message` asks of it, or `None` where it asks nothing.

    The university it names, or the person's own. Nothing is read from the database for a message
    that could not be about one, which is nearly every message.
    """
    if not campus.may_ask(message, previous):
        return None
    known = await catalogue.universities_known(
        session, arabic=user.preferred_language is Language.AR
    )
    named = campus.named_in(message, previous, {one: one.known_by for one in known})
    ask = campus.asked(message, previous, named=bool(named))
    if ask is None:
        return None
    today = at.local().date()
    about = named[:MAX_UNIVERSITIES] or [one for one in known if one.id == user.university_id]
    blocks = []
    for one in about:
        book = await catalogue.handbook_of(session, one.id)
        block = campus.told(book, one.label, ask, today) if book is not None else None
        if block is not None:
            blocks.append(block)
    if not about:
        return None
    return Published(place=" ".join(one.label for one in about), told="\n\n".join(blocks) or None)


async def exams_for(
    session: AsyncSession,
    user: User,
    *,
    course: CourseContext | None,
    mentioned: Sequence[str],
    every: bool,
    at: datetime,
) -> tuple[exam_dates.SavedExam, ...]:
    """The exam dates a message bears on (§8.3.1, §32.130): `every` one ahead where it plans study
    or asks about exams in general, else those of the course it is about or names, else none.

    Never read for a thread a group shares: when someone sits an exam is theirs to tell (§16.5.1).
    """
    if not every and course is None and not mentioned:
        return ()
    ahead = await exam_dates.ahead(session, user.id, now=at)
    if every:
        return ahead
    arabic = user.preferred_language is Language.AR
    return tuple(
        entry
        for entry in ahead
        if (course is not None and entry.exam.course_id == course.id)
        or entry.course_label(arabic=arabic) in mentioned
    )


def research_suggestion_applies(
    decision: routing.RoutingDecision, access: DeepResearchAccess, threshold: float
) -> bool:
    """Whether §12.2's auto-suggested door is worth surfacing on this turn.

    Two halves, both required, and each rules out a different wrong audience. **The tier has
    to be able to act on it** — the second threshold is moot for an Idle student, and the
    clause that produces the score is not even sent there (`routing.escalation_applies`), so a
    score that crossed this threshold does not exist for them. **The score has to cross the
    configured threshold**, which is what "this reads as a question that needs more than the
    baseline pass" means (§6.3). Emitting it otherwise would spend the tier-gated quota
    silently — the exact thing the auto-suggested door exists to prevent.
    """
    return routing.escalation_applies(access) and decision.deep_research_score >= threshold


def screened(
    batch: Sequence[StreamEvent], screens: script_guard.Screens | None
) -> Iterator[StreamEvent]:
    """`batch` without the text `screens` holds back: everything from the first Chinese
    characters the turn was not given (`script_guard`). `None` screens nothing."""
    for event in batch:
        if screens is None or not isinstance(event, ContentDelta | ReasoningDelta):
            yield event
            continue
        screen = screens.answer if isinstance(event, ContentDelta) else screens.thinking
        if text := screen.passed(event.text):
            yield replace(event, text=text)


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
        record.finish_reason = event.finish_reason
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
        memory_lexing: memory_service.Lexing,
        embed: EmbedFn | None = None,
        embedding_model: str | None = None,
        diagram_max_characters: int = 20_000,
        attachment_byte_budget: int = 262_144,
        summaries: compaction.SummaryCache | None = None,
        storage: ObjectStorage | None = None,
        workspace: workspace_reads.WorkspaceReads | None = None,
    ) -> None:
        self._database = database
        self._workspace = workspace
        """The student's own documents and practice (`workspace_reads`). `None` for the evaluation
        harnesses, whose accounts have neither."""
        self._metered = metered
        self._stream = stream
        self._knowledge = knowledge
        self._budget = context_budget
        self._memory_lexing = memory_lexing
        """The text-search configurations memory's keyword arm lexes with (§11.5)."""
        self._embed = embed
        self._embedding_model = embedding_model
        """The model `embed` uses, which a fact's vector must share to be ranked (§32.14)."""
        self._diagram_max_characters = diagram_max_characters
        """`diagram_max_characters`, the bound an answer's diagram blocks are judged by."""
        self._attachment_byte_budget = attachment_byte_budget
        """`inference_attachment_byte_budget`, the most attachment text one request carries
        (§9.3). Read here as well as at the wire so that only the files that will fit are ever
        read out of the database."""
        self._storage = storage
        """Where uploads are kept, so an image attachment reaches the model as its pixels too
        (`attachment_context.wire_attachments`); `None` sends every attachment as text alone."""
        self._summaries = summaries
        """§8.6's summary cache, or `None` where the caller runs turns without one.

        **No cache is no compaction, and that is the honest coupling**: the whole economy of
        §8.6 is spending one call so every call after it stops paying for a growing history,
        and a deployment that could not remember the summary would pay that call on every
        turn of a long thread instead. The evaluation harnesses pass none, and compact
        nothing, because their threads are three turns long and `COMPACTION_THRESHOLD` is
        forty."""

    def effort(self, dial: str) -> str:
        """The reasoning level this runner sends for a chat turn (§9.5, §32.34).

        One method rather than three identical calls, because three call sites — the
        `generations` row `prepare` writes, the generation itself, and §10.12's corrective
        regeneration — must agree on what was sent, and a recorded effort that differs from
        the effort on the wire is a row that lies about the turn it describes.

        It is also the seam the reasoning-effort experiment drives
        (`tools/thinking_effort.py`, `eval/thinking/`): an arm pins the effort here and
        every other step of the turn stays the production one, exactly as
        `tools/gold_answers.py`'s recorder overrides `ground` and `assemble`.
        """
        return effort_for(Purpose.CHAT, dial, self._metered.client.levels)

    def level_of(self, user: User, subscription: Subscription, *, asked: str | None = None) -> str:
        """The level `user`'s turn runs at under `subscription`: their stored level, held to what
        the plan permits now (`entitlements.permitted_level`, §9.5). `asked` is the level a Kit
        caller chose for this one answer, in place of the stored one and held to the same plan.

        **Decided once, when the turn is admitted.** The conductor
        records it on the `generations` row (`open_turn`), and the worker runs the turn at what
        the row recorded (`compose`), so a stored preference never reaches above the plan and
        nothing that changes after admission changes the level a turn runs at."""
        return permitted_level(
            entitlements_for(subscription),
            asked or user.reasoning_default,
            self._metered.client.levels,
        )

    # ------------------------------------------------------------------ preparation ---

    def answer_room(self, level: str, at: datetime) -> Decimal:
        """The least a turn's answer at `level` can be cleared for: the room the student's
        31-day cost ceiling must have for the turn to start (`CreditService.reserve`'s `room`,
        §32.108).

        A turn is worth nothing without its answer, and the answer is cleared at the most it
        can cost: its prompt, and the level's whole output cap (`call_bound`). The cap is known
        before there is a prompt, so a turn the ceiling has no room for even that much of is
        refused before the message is written, with the instant the ceiling lifts, rather than
        at its first call with the message already in the thread. What the prompt adds is
        known only once it is built, and can still refuse the call there.
        """
        return call_bound(
            self._metered.credits,
            input_tokens=0,
            max_output_tokens=self._metered.client.max_output_tokens(self.effort(level)),
            at=at,
        )

    async def ensure_fits(self, user: User, content: str) -> None:
        """§8.4's floor, against this runner's own budget: region A and `content` together.

        Asked before a submission is stored (`chat/conductor.py`), so a message too long to
        ever be answered is refused while the student still has it in front of them —
        nothing written, nothing reserved — and asked again when the turn is composed. Callers
        pass the content with the most skill text it could still carry folded in
        (`services.skills.worst_case`), so a skill the router picks later can never be what
        tips a turn over.

        **Counted on a worker thread**, because counting is linear in a message that may run
        to megabytes, and doing it on the event loop stalled every other request the replica
        was serving for as long as it took.
        """
        await asyncio.to_thread(
            assembly.ensure_floor_fits,
            language=language_of(user),
            turn=assembly.Turn(content=content),
            budget=self._budget,
        )

    async def embedding_for(
        self,
        query: str,
        *,
        user_id: uuid.UUID | None = None,
        reservation_id: uuid.UUID | None = None,
    ) -> tuple[tuple[float, ...] | None, tuple[ModelCall, ...]]:
        """The turn's one query vector, or `None`, and the calls still to be charged (§11.5,
        §11.6, §10.5).

        Best-effort by design and at both call sites: without it §11.5's memory ranking
        keeps its keyword and recency arms and §10.5's retrieval keeps its lexical arm.
        Degradation, not a disabled layer. The calls are returned whatever the outcome,
        because the provider billed them.

        **Where the turn is admitted the embedding clears the student's ceiling first**
        (§32.108), and is charged to it here. A student the ceiling refuses at this point could not
        afford the far larger model call that follows either.
        """
        if self._embed is None:
            return None, ()
        credits_service = self._metered.credits
        clearance: CallClearance | None = None
        if reservation_id is not None and user_id is not None and self._embedding_model is not None:
            clearance = await credits_service.open_compute_call(
                user_id=user_id,
                reservation_id=reservation_id,
                model=self._embedding_model,
                estimated_input_tokens=count_text(query)
                * embedding_attempts(credits_service.settings),
                now=now(),
            )
            if not clearance.allowed:
                return None, ()
        try:
            embedded = await self._embed(query)
        except Exception:
            logger.warning("Query embedding unavailable; ranking without it", exc_info=True)
            embedded = Embedded(vectors=None, calls=())
        vector = embedded.vectors[0] if embedded.vectors else None
        calls = embedded.calls
        if reservation_id is not None:
            exposure = clearance.exposure if clearance is not None else None
            for index, call in enumerate(calls):
                await credits_service.record_use(
                    reservation_id=reservation_id,
                    call=call,
                    resolved=(exposure,) if exposure is not None and index == 0 else (),
                )
            if exposure is not None and not calls:
                await credits_service.conclude_call(
                    reservation_id=reservation_id, exposure=exposure, billed=True
                )
            calls = ()
        return (tuple(vector) if vector is not None else None), calls

    async def memories(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        query: str,
        embedding: Sequence[float] | None,
    ) -> tuple[memory_service.RankedMemory, ...]:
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
                lexing=self._memory_lexing,
                embedding=embedding,
                embedding_model=self._embedding_model,
            )
        except Exception:
            logger.warning("Memory unavailable for this turn; answering without it", exc_info=True)
            return ()
        return ranked

    async def open_turn(
        self,
        session: AsyncSession,
        *,
        user: User,
        thread: Thread,
        content: str,
        parent: MessageRow | None,
        idempotency_key: str | None,
        level: str,
        at_tip: bool = False,
        through: MessageRow | None = None,
        reservation_id: uuid.UUID | None = None,
        attachment_ids: Sequence[uuid.UUID] = (),
        skills: Sequence[str] = (),
    ) -> Opened:
        """§7.2's durability ordering: the student's message, the empty assistant message
        and the `generations` row, written **before** anything expensive happens.

        In the caller's transaction, under the thread's lock (`service.hold`), so the start
        of a turn is one decision with whatever else the caller records beside it — the
        conductor marks the submission running in the same commit. `at_tip` asks for a new
        turn — the parent is the active path's last message *as it stands once the lock is
        held*, and `parent` is ignored — while an edit or an alternative passes the
        `parent` it stands beneath. Two participants starting turns at once therefore
        extend the conversation one after the other instead of forking it. `through`, with
        `at_tip`, is the visible message whose branch the student chose to continue (§7.3):
        the tip is then that branch's, read under the same lock (`service.branch_tip`).

        The assistant message exists with `""`, which is a turn that has not answered yet —
        a state the schema can hold honestly because §9.3 makes the column non-null.
        `reservation_id`, where the caller has already reserved (§18.5), is recorded on the
        generation at once, so a worker that dies before its first chunk still leaves the
        reservation findable by the sweeper that closes it.

        `user` is the **acting** participant, never assumed to be the thread's creator: it
        is who authored both messages and who is metered (§16.5's no pooling). `skills` are the
        identifiers the student attached, recorded on their message (§15.6). `level` is the one
        the turn was admitted at (`level_of`), so the row records the effort it runs at.
        """
        effort = self.effort(level)
        await service.hold(session, thread.id)
        if at_tip:
            parent = await service.branch_tip(
                session, thread.id, through.id if through is not None else None
            )
        user_message = await service.append(
            session,
            thread,
            role=MessageRole.USER,
            content=content,
            parent=parent,
            author=user.id,
        )
        if skills:
            user_message.skills = list(skills)
        if attachment_ids:
            # The message points at the files it carries and never copies them (§4.3): an edit
            # or a regenerated answer references its parent's rows.
            await attachment_context.attach(session, user_message.id, attachment_ids)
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
            reasoning_effort=effort,
            idempotency_key=idempotency_key,
        )
        if reservation_id is not None:
            generation.reservation_id = reservation_id
            await session.flush()
        return Opened(
            user_message_id=user_message.id,
            assistant_message_id=assistant_message.id,
            generation_id=generation.id,
        )

    async def compose(
        self,
        *,
        user: User,
        level: str,
        thread: Thread,
        opened: Opened,
        content: str,
        university: str | None,
        major: str | None,
        scope: Scope | None = None,
        skills: Sequence[Skill] = (),
        situation: assembly.Situation | None = None,
        label: Callable[[MessageRow], str] | None = None,
        reservation_id: uuid.UUID | None = None,
        course: CourseContext | None = None,
        instructions: str | None = None,
    ) -> Prepared:
        """Everything the turn reads, gathered once its rows exist, after §8.4's floor check.

        **The history is the new message's own lineage**, not the thread's present path:
        it is exactly the conversation the turn was written at the end of, whatever has
        happened in the thread since it started (`service.lineage`).

        **A shared thread's turn draws on nothing private to the asker but their profile**
        (§16.5.1): no memory is selected, the personal-material rung reads only material
        the student explicitly scoped (`SourceRequest.shared`), and `situation` tells the
        model whose conversation this is. `label` marks each earlier student message with
        its author, and the current one with the asker's name.

        **Nor does a Kit turn whose key does not have Knows me** (§16.7), and it draws on less:
        the `user` handed in is then a `stranger` (`kit_threads.reader_of`), which has no name,
        role, studies or place to put in front of the model. `instructions` are the caller's own,
        and go with the message (`inference.caller`): behind Eulen's rules, never dropped, and no
        part of the words that are classified for, embedded or searched.

        **What is left of §8.4 here is region A plus the current turn**, the one part that
        depends on neither retrieval nor memory: nothing later can make those fit, so
        `ContextTooLargeError` here is a refusal at the first moment the answer is knowable —
        checked before the query is embedded, so a refused turn has cost nothing at all.

        `reservation_id` is the turn's action where it was admitted before it was composed (the
        conductor's); the query embedding is charged to it the moment it is made, so no
        failure between here and the answer can lose that cost.

        **`level` is the one the turn was admitted at** — its row
        records it (`open_turn`) — and the turn runs at it, never at a level re-derived here: a
        dial moved or a plan changed while the turn waited for a worker changes nothing an
        admitted turn sends. Council runs at its stored setting for the
        same reason. A level the served model no longer offers is refused here, before anything
        is spent, rather than sent as some other level.

        **`skills` are the student's own choice, already checked** (§15.6). They are not folded
        in here: the router may add one for a category they left empty, so the turn's skills are
        known only once it has classified (`run`). What is checked here is that the floor fits
        with the most skill text the turn could still carry (`services.skills.worst_case`), and
        what `Prepared.words` keeps is the student's own words — which is what is classified,
        embedded and searched. A skill's instruction reaches only the answer's own call, and is
        never stored (§15.2, §32.50).
        """
        dial = self._metered.client.levels.require(level)
        shared = not thread.draws_on_its_owner

        async with self._database.session() as session:
            written = await session.get(MessageRow, opened.user_message_id)
            if written is None:  # pragma: no cover — the row `open_turn` wrote
                raise RuntimeError("A started turn's message no longer exists.")
            path = await service.lineage(session, written)
            history = [row for row in path if row.id != written.id]
        carried = await attachment_context.wire_attachments(
            self._database,
            [row.id for row in history if row.role is MessageRole.USER] + [written.id],
            byte_budget=self._attachment_byte_budget,
            storage=self._storage,
        )
        depth = sum(1 for row in history if row.role is MessageRole.USER) + 1
        answered = [row for row in history if row.role is MessageRole.ASSISTANT]
        previous_skills = skill_library.recall(answered[-1].skills) if answered else ()

        effective_content = content
        if label is not None and situation is not None and situation.asker is not None:
            effective_content = assembly.attributed(effective_content, situation.asker)
        effective_content = caller.under(instructions, effective_content)
        language = language_of(user)
        await self.ensure_fits(
            user, skill_library.fold(skill_library.worst_case(skills, chat=True), effective_content)
        )

        summary, summarised, pending = await self._compaction_plan(
            thread_id=str(thread.id),
            path=path,
            history=history,
            label=label,
            carried=carried,
        )

        embedding, embedding_calls = await self.embedding_for(
            content, user_id=user.id, reservation_id=reservation_id
        )

        selected: tuple[memory_service.RankedMemory, ...] = ()
        if not shared:
            async with self._database.session() as session:
                selected = await self.memories(session, user.id, content, embedding)
        at = now()
        moment = assembly.Moment(at=at, timezone_name=user.timezone)
        async with self._database.session() as session:
            work_block = await work_record.for_turn(session, thread.id, path)
            asked = [row for row in history if row.role is MessageRole.USER]
            about = await about_of(
                session,
                user,
                content,
                previous=asked[-1].content if asked else None,
                course=course,
                shared=shared,
                at=at,
            )
            # A group's conversation is told none of it: which university's rules an answer rests
            # on says where the person asking studies (§16.5.1).
            published = (
                await campus_of(
                    session,
                    user,
                    content,
                    previous=asked[-1].content if asked else None,
                    at=moment,
                )
                if thread.shared_thread_id is None
                else None
            )
            practice = None
            documents: tuple[WireAttachment, ...] = ()
            if self._workspace is not None:
                # What they got wrong is theirs alone, so never in a shared thread (§16.5.1); a
                # document they named themselves is one they chose to bring.
                if (
                    not shared
                    and course is not None
                    and user.role is Role.STUDENT
                    and audience.Purpose.EXAM in about.purposes
                ):
                    practice = workspace_reads.practice_block(
                        await self._workspace.recent_misses(
                            session,
                            user_id=user.id,
                            course_id=course.id,
                            limit=workspace_reads.MISSES,
                        )
                    )
                if scope is not None and scope.kind is ScopeKind.DOCUMENT:
                    documents = workspace_reads.attached(
                        scope.ids,
                        await self._workspace.documents(
                            session, user_id=user.id, document_ids=scope.ids
                        ),
                    )

        return Prepared(
            thread=thread,
            user_message_id=opened.user_message_id,
            assistant_message_id=opened.assistant_message_id,
            generation_id=opened.generation_id,
            language=language,
            profile=profile_of(user, university, major, about, at=at),
            guidance="\n\n".join(
                part
                for part in (
                    practice,
                    audience.guidance(
                        user.role if isinstance(user.role, Role) else None, about.purposes
                    ),
                    # A place is named as their own screen names it, whatever they write in.
                    guide.told(content, user.preferred_language),
                )
                if part is not None
            )
            or None,
            history=wire_history(history, label=label, attachments=carried),
            attachments=(*carried.get(written.id, ()), *documents),
            words=content,
            content=effective_content,
            memories=tuple(entry.content for entry in selected),
            memory_selection=selected,
            embedding=embedding,
            # A turn about a course ranks the books of the course's university, whichever
            # university the student is at: any course can be studied (`Scope.course_id`).
            silo=Silo(
                university_id=(
                    course.university_id
                    if course is not None and scope is not None and scope.course_id is not None
                    else user.university_id
                ),
                major_id=user.major_id,
            ),
            scope=scope,
            campus=published.told if published is not None else None,
            place=published.place if published is not None else None,
            course_terms=course.terms if course is not None else None,
            user_id=user.id,
            dial=dial,
            depth=depth,
            shared=shared,
            skills=tuple(skills),
            previous_skills=previous_skills,
            situation=situation,
            embedding_calls=embedding_calls,
            moment=moment,
            summary=summary,
            summarised_prefix=summarised,
            compaction=pending,
            answers=tuple(row.id for row in reversed(answered) if row.content)[
                : recall.CITED_ANSWERS
            ],
            parent_message_id=written.parent_message_id,
            work=work_block,
        )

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
        scope: Scope | None = None,
        skills: Sequence[Skill] = (),
    ) -> Prepared:
        """`open_turn` and `compose` in one, for a caller running a turn in its own process.

        The evaluation harnesses run turns this way (`tools/`), without a queue: they own
        the thread and run one turn at a time. The product runs every turn through
        `chat/conductor.py`, which opens a turn in the transaction that starts it and
        composes it on the worker that runs it.

        A turn whose floor does not fit is closed out as refused before the error is
        raised, so no row is left claiming to be in flight. The student's plan is read here, as
        the conductor reads it, so a harness's turn is held to it exactly as a product turn is
        (`level_of`).
        """
        async with self._database.session() as session:
            level = self.level_of(user, await resolve_subscription(session, user.id))
            opened = await self.open_turn(
                session,
                user=user,
                thread=thread,
                content=content,
                parent=parent,
                idempotency_key=idempotency_key,
                level=level,
                at_tip=at_tip,
                skills=skill_library.identifiers(skills),
            )
        try:
            return await self.compose(
                user=user,
                level=level,
                thread=thread,
                opened=opened,
                content=content,
                university=university,
                major=major,
                scope=scope,
                skills=skills,
            )
        except assembly.ContextTooLargeError:
            await self.refuse(opened.generation_id, opened.assistant_message_id)
            raise

    async def refuse(self, generation_id: uuid.UUID, assistant_message_id: uuid.UUID) -> None:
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

        It releases nothing: `prepare` is refused before anything is reserved. That is why
        this is not `_fail`, whose log line reports a released reservation.
        """
        async with self._database.session() as session:
            generation = await session.get(Generation, generation_id)
            if generation is not None:
                generation.status = GenerationStatus.FAILED
                generation.error_code = ErrorCode.CONTEXT_TOO_LARGE.value
            await service.hide_unanswered(session, assistant_message_id, now())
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
        The replay is the conversation **as this turn will send it**: a compaction summary
        leads, in the same shape `assembly.history` gives the answer's own call, so the two
        share a prefix and the classified turn is the turn that gets answered (§8.6).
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
                *assembly.history(prepared.history[prepared.summarised_prefix :], prepared.summary),
                WireMessage.user(prepared.content),
            ),
            registered=registered,
            escalation=routing.escalation_applies(access),
            thread_id=str(prepared.thread.id),
            parent_id=prepared.parent_message_id,
            content=prepared.words,
            on_queued=on_queued,
            previous_skills=prepared.previous_skills,
            chosen_skills=prepared.skills,
        )

    async def ground(
        self,
        prepared: Prepared,
        decision: routing.RoutingDecision,
        reservation_id: uuid.UUID | None = None,
    ) -> retrieval.Grounding:
        """Walk §10.1.1's hierarchy, or don't (§10.2, §10.11).

        A turn the classifier said needs no retrieval walks nothing and records nothing —
        an ordinary conversational exchange has no rungs to report on, and five
        `not_checked` rows about a decision nobody acted on would make §25.3's distribution
        mostly noise about greetings.

        **A turn about a file the student named always walks** (`Scope.names_files`). Naming it
        says where the answer is to come from, and the classifier is shown only the words.

        **Either way, what this conversation already found is looked through too** (`_cited`).
        A question about a source cited two messages ago needs that passage and no search; and
        one that does search, to compare, needs the old passage beside the new ones. They go
        last, so a tight budget drops them first.
        """
        names_files = prepared.scope is not None and prepared.scope.names_files
        if decision.needs_retrieval or names_files:
            grounding = await self._descend(prepared, decision, reservation_id)
        else:
            grounding = retrieval.Grounding(needed=False)
        again = await self._cited(
            prepared, decision, held=[passage.chunk_id for passage in grounding.passages]
        )
        if not again:
            return grounding
        return replace(grounding, passages=(*grounding.passages, *again), needed=True)

    async def _cited(
        self, prepared: Prepared, decision: routing.RoutingDecision, *, held: Sequence[uuid.UUID]
    ) -> tuple[passages.Passage, ...]:
        """The passages earlier answers here cited that this message needs again
        (`recall.evidence`).

        **Nothing where the student named what to answer from** (`Prepared.scope`): that choice
        covers the whole turn. **In a shared thread, only what belongs to no one student**
        (§16.5.1): the group has seen an answer's quotation from a member's file, which is less
        than the passage around it.

        **Never a paper retracted since** (`retraction.withdrawn`, §32.164), unless the student
        saved it, and then the passage says that it was (`retraction.noted`, §32.166). Asked of the
        few that are chosen, so a turn that needs no old evidence asks nothing.

        Degrades, never fails: a turn that cannot read its old evidence, or cannot tell whether it
        still stands, answers without it.
        """
        if not prepared.answers or (prepared.scope is not None and prepared.scope.names_sources):
            return ()
        user_id = None if prepared.shared else prepared.user_id
        try:
            async with self._database.session() as session:
                chunks = await service.cited_chunks(session, prepared.answers)
                rested = [chunks[answer] for answer in prepared.answers if answer in chunks]
                ago = {
                    chunk: index
                    for index in reversed(range(len(rested)))
                    for chunk in rested[index]
                }
                found = await retrieval.recover(
                    session, user_id=user_id, chunk_ids=sorted(ago, key=ago.__getitem__)
                )
            chosen = await asyncio.to_thread(
                recall.evidence,
                prepared.words,
                (*decision.retrieval_phrases, *decision.retrieval_terms),
                [recall.Cited(passage, ago[passage.chunk_id]) for passage in found],
                held=held,
            )
            if not chosen:
                return ()
            gone = await retraction.withdrawn(
                self._database, {passage.document_id for passage in chosen}, user_id=user_id
            )
        except Exception:
            logger.warning(
                "Earlier evidence unavailable for this turn; answering without it", exc_info=True
            )
            return ()
        return await retraction.noted(
            self._database, [passage for passage in chosen if passage.document_id not in gone]
        )

    async def _recalled(self, prepared: Prepared, decision: routing.RoutingDecision) -> str | None:
        """The original words this message needs from the span a summary stands in for
        (`recall.excerpts`), or on a conversation's opening from the student's earlier
        conversations (`recall.across`), or `None`. On a worker thread: it reads the whole span,
        and a long one takes tens of milliseconds every other request on the loop would wait
        through."""
        hints = (*decision.retrieval_phrases, *decision.retrieval_terms)
        if prepared.summary is not None:
            return await asyncio.to_thread(
                recall.excerpts,
                prepared.words,
                hints,
                prepared.history[: prepared.summarised_prefix],
            )
        return await self._across(prepared, hints)

    async def _across(self, prepared: Prepared, hints: Sequence[str]) -> str | None:
        """What this conversation's opening needs from the student's earlier ones (`recall.across`).

        **Only on the opening** (`recall.ACROSS_OPENING`): past it the conversation answers from
        its own history. **Nothing in a shared thread** (§16.5.1): a group's conversation is not
        the place for one member's earlier work, and memory is withheld there for the same
        reason. **Nothing where the student named what to answer from** (`Prepared.scope`): that
        choice covers the whole turn.

        Degrades, never fails: a turn that cannot read the earlier conversations answers without
        them, as one whose memory store is unreachable does (§11.6).
        """
        if (
            prepared.shared
            or (prepared.scope is not None and prepared.scope.names_sources)
            or len(prepared.history) >= recall.ACROSS_OPENING
        ):
            return None
        try:
            async with self._database.session() as session:
                found = await service.earlier_conversations(
                    session,
                    prepared.user_id,
                    excluding=prepared.thread.id,
                    threads=recall.ACROSS_THREADS,
                    messages=recall.ACROSS_MESSAGES,
                )
                conversations = [
                    recall.Conversation(
                        title=earlier.thread.title,
                        active_on=earlier.thread.last_activity_at.date(),
                        messages=wire_history(earlier.path),
                    )
                    for earlier in found
                ]
        except Exception:
            logger.warning(
                "Earlier conversations unavailable for this turn; answering without them",
                exc_info=True,
            )
            return None
        if not conversations:
            return None
        return await asyncio.to_thread(recall.across, prepared.words, hints, conversations)

    async def _descend(
        self,
        prepared: Prepared,
        decision: routing.RoutingDecision,
        reservation_id: uuid.UUID | None,
    ) -> retrieval.Grounding:
        """One walk down the sources this turn's classification allows (§10.1.1).

        **The web is one of them whatever the router named** (§32.161): a turn that retrieves is
        asking what is out there, and the student's own switch and allowance are what decide
        whether the web may be asked. Where the router did name it, the question is about
        something current, so it is asked even if stored material fills the answer.
        """
        request = SourceRequest(
            query=prepared.words,
            thread_id=prepared.thread.id,
            typed=prepared.words,
            hint=decision.scope_hint,
            about=prepared.course_terms,
            place=prepared.place,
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
            reservation_id=reservation_id,
            scope=prepared.scope,
            shared=prepared.shared,
        )
        return await retrieval.descend(
            self._knowledge.registry,
            request=request,
            budget=self._knowledge.budget(),
            eligible=(*decision.sources, SourceKind.WEB_SEARCH) if decision.sources else None,
            top_k=self._knowledge.top_k,
            required={SourceKind.WEB_SEARCH} & set(decision.sources),
        )

    def assemble(
        self,
        prepared: Prepared,
        grounding: retrieval.Grounding,
        applied: Sequence[Skill] = (),
    ) -> assembly.Assembly:
        """§8's three regions, with §10's passages at priority 4.

        Cannot raise: `prepare` has already proved that region A plus the current turn fit,
        and everything this adds — the profile, the passages, memory, history — is
        evictable beneath them. That is not an assumption about the inputs; it is §8.4's
        priority order, which is why the floor check is the only one that can refuse — and
        `compose` checked it with the most skill text `applied` could hold.

        **`applied` is folded ahead of the student's words in the current turn** (§15.2): the
        skills' instructions read as though the student had typed them, in this call only.

        **The history is what compaction left of it** (§8.6): a summary standing in for the
        spans it covers, then whatever came after them. Both arrive on `prepared`, which
        `run` has already replaced with the summary this turn actually computed where one
        was pending.
        """
        states = grounding.states()
        files_only = prepared.scope is not None and prepared.scope.names_files

        def render(count: int) -> str | None:
            return passages.block(grounding.passages[:count], states, files_only=files_only)

        return assembly.assemble(
            language=prepared.language,
            profile=prepared.profile,
            memories=prepared.memories,
            history_messages=prepared.history[prepared.summarised_prefix :],
            turn=assembly.Turn(
                content=skill_library.fold(applied, prepared.content),
                attachments=prepared.attachments,
            ),
            budget=self._budget,
            grounding=render if grounding.needed else None,
            passage_count=len(grounding.passages),
            situation=prepared.situation,
            moment=prepared.moment,
            summary=prepared.summary,
            recalled=prepared.recalled,
            work=prepared.work,
            guidance=prepared.guidance,
            campus=prepared.campus,
        )

    # ------------------------------------------------------------------ compaction ---

    async def _compaction_plan(
        self,
        *,
        thread_id: str,
        path: Sequence[MessageRow],
        history: Sequence[MessageRow],
        label: Callable[[MessageRow], str] | None,
        carried: Mapping[uuid.UUID, tuple[WireAttachment, ...]],
    ) -> tuple[str | None, int, compaction.Pending | None]:
        """What this turn sends in place of its oldest spans, and whether it must compact.

        Three answers from one pass over the rows `compose` has already read:

        - **A summary to send**, where a previous turn's is still usable, and how many of this
          turn's history messages it stands in for.
        - **A compaction to make**, where the messages *beyond* whatever is already covered
          have grown past `COMPACTION_THRESHOLD` again — the whole span, re-read from the
          thread's first message (§32.31), because a summary of a summary degrades and a
          thread is retained indefinitely (§4.6).

        **Usability is checked, not assumed.** A summary is only applied where this turn's
        history opens with exactly the messages it was written from: on another branch (§7.3), or
        once one of them is deleted, it says what this conversation does not hold. One that does
        not fit costs one compaction call.

        **No cache is no compaction** (`TurnRunner.summaries`): a deployment that could not
        remember a summary would pay the call on every turn of a long thread.
        """
        if self._summaries is None:
            return None, 0, None
        latest = await self._summaries.latest(thread_id)
        summary: str | None = None
        boundary = 0
        if latest is not None:
            span, text = latest
            replaced = history[: span.messages]
            if replaced and compaction.Span.of(replaced) == span:
                summary, boundary = text, span.messages
        covered = len(wire_history(history[:boundary], label=label, attachments=carried))
        uncovered = history[boundary:]
        # On a worker thread: a long thread's text is counted here, and counting on the loop would
        # stall every other request this process is serving (§32.120).
        if not await asyncio.to_thread(compaction.due, (*uncovered, path[-1])):
            return summary, covered, None
        sources, pending_span = await asyncio.to_thread(compaction.sources_for, path)
        if pending_span is None:  # pragma: no cover — `due` is the length test `sources_for` makes
            return summary, covered, None
        return (
            summary,
            covered,
            compaction.Pending(
                span=pending_span,
                covers=len(wire_history(sources, label=label, attachments=carried)),
            ),
        )

    async def _compact(
        self,
        metered: MeteredTurn,
        prepared: Prepared,
        pending: compaction.Pending,
        on_queued: Callable[[], Awaitable[None]],
    ) -> Prepared:
        """Make the compaction this turn is due, and return the turn that answers with it.

        **Inside the metered turn, and charged to it** (§8.6, §9.4 rule 2): it is an auxiliary
        call like the router's, and an auxiliary call is billed to the turn that caused it at
        exactly what it cost.

        **The call appends, never prepends** (§32.32). It replays the system prompt and the head
        the summary is to replace, as the turns before it sent them, so what the provider still
        holds of that prefix is read from its cache, and adds one trailing instruction.

        **A compaction that fails is not a failed turn.** A provider that refuses the call, or
        answers it with nothing, leaves the turn exactly as it would have been without one:
        the history goes out uncollapsed and the student is answered. Losing the economy is a
        cost; losing the answer to keep it would be a defect. A summary the provider stopped
        at the output bound is refused the same way: it ends mid-thought, stands in for every
        message it covers for the thirty days it is cached, and nobody has read it.
        """
        request = InferenceRequest(
            messages=compaction.request_messages(
                (region_a(prepared.language), *prepared.history[: pending.covers])
            ),
            purpose=Purpose.COMPACTION,
            # The turn's own level, not `None`: compaction is summarisation rather than
            # classification, so §9.5's internal level is deliberately not open to it
            # (`reasoning.UNREASONED_PURPOSES` names exactly router, memory and titling) —
            # and `effort_for` refuses a reasoned purpose without a level rather than
            # silently serving a student the cheapest possible summary.
            effort=effort_for(Purpose.COMPACTION, prepared.dial, metered.levels),
        )
        try:
            completion = await metered.complete(request, on_queued=on_queued)
        except InferenceError:
            logger.warning(
                "Compaction failed; this turn answers from its history uncollapsed",
                exc_info=True,
                extra={"generation_id": str(prepared.generation_id)},
            )
            return replace(prepared, compaction=None)
        if truncated(completion.finish_reason):
            logger.warning(
                "Compaction was cut off at its output bound; this turn answers from its "
                "history uncollapsed",
                extra={"generation_id": str(prepared.generation_id)},
            )
            return replace(prepared, compaction=None)
        summary = completion.message.content.strip()
        if not summary:
            # Fail-closed on an empty summary (§8.6): nothing derived from nothing, and a
            # `[earlier in this conversation]` block with no content under it is worse than
            # the history it would have replaced.
            logger.warning(
                "Compaction produced nothing; this turn answers from its history uncollapsed",
                extra={"generation_id": str(prepared.generation_id)},
            )
            return replace(prepared, compaction=None)
        # The summary stands in for the messages it covers on every later turn, so Chinese
        # characters none of them holds are written again before it is kept (§32.154).
        summary = await script_guard.Guard(
            script_guard.shown(request.messages, answers=True),
            request.purpose,
            metered.complete,
            metered.levels,
            # Without the last message, which is the instruction to summarise.
            person=script_guard.asked(request.messages[:-1]),
        ).text(summary)
        if self._summaries is not None:
            await self._summaries.set(pending.span, summary)
        return replace(prepared, summary=summary, summarised_prefix=pending.covers, compaction=None)

    # ------------------------------------------------------------------- the answer ---

    async def run(
        self,
        prepared: Prepared,
        subscription: Subscription,
        *,
        reservation: Reservation | None = None,
        interrupt: Interrupt | None = None,
    ) -> AsyncIterator[Event]:
        """Run the generation, mirroring every event (§7.5, §10.12, §20.3, §7.9).

        Each released event is offered to the Redis stream (`AnswerStream`) **before** it is
        yielded, so an event a client saw is always an event a reattachment can replay — the
        other order leaves a window in which a chunk was delivered and then lost.

        **A grounded turn's content deltas are not released as they arrive.** They are
        neither yielded nor mirrored, because §10.12's remedy for a fabricated citation is
        to regenerate, and a chunk already written to the reattachment buffer is a chunk a
        second client can still read. See this module's docstring for the trade.

        **Chinese characters the turn was not given are never released** (§32.154). Each
        stream, the answer and the thinking, stops at the first of them (`screened`); once the
        provider has finished, what was held is released with those sentences written again
        (`_restored`). A turn stopped while text is held keeps what was released.

        `reservation`, where given, is one the caller took when the turn started (§18.5);
        it is adopted rather than a second one taken. `prepare`'s callers pass none and the
        turn reserves for itself.

        **`interrupt` stops the turn wherever it is** (§7.9) — classifying, retrieving,
        waiting for admission, or mid-answer. What was already produced is kept: an
        ungrounded answer as far as it streamed, a grounded one with its unverifiable
        citations stripped (§10.12's own terminal state), because what a student asked to
        be stopped is the rest of the answer, not what they have already read. The student
        is charged for the work performed and nothing else (§18.5): completed calls at
        their reported usage, and the interrupted generation by the prompt's estimate and
        the tokens actually received (`MeteredTurn.record_interrupted`). A turn stopped
        before any work is released whole.

        A provider failure is emitted as a typed error event and the generation is marked
        `failed`. The reservation has already been released by `MeteredInference` at that
        point (§20.5), so a student is charged for nothing.
        """
        record = TurnRecord()
        marks = Marks(queued_at=now())
        live = streaming.AnswerStream(self._stream, prepared.generation_id)
        stopped_by: uuid.UUID | None = None

        async def on_queued() -> None:
            await live.publish(streaming.queued())

        block = (
            self._metered.adopt(subscription, reservation)
            if reservation is not None
            else self._metered.turn(subscription, action=Action.REASONING_MESSAGE)
        )
        turn: MeteredTurn | None = None
        """The metered turn, once it is admitted, for the handlers outside its block.

        Bound separately because `except InferenceError` below sits outside the `async with`
        and has no other way to reach the instant §20.2 admitted the generation — which is a
        mark a failing turn needs more than a successful one does, since a timeout is exactly
        the case where "how long did it wait" is the question.
        """
        try:
            async with block as metered:
                turn = metered
                # Recorded before the first chunk, so the post-turn jobs can attribute
                # their auxiliary calls to this turn even if the process dies mid-stream
                # (§18.6, §9.4 rule 2).
                await self._begin(prepared.generation_id, metered.reservation.id)
                for call in prepared.embedding_calls:
                    metered.record_call(call)
                assembled: assembly.Assembly | None = None
                # What a grounded answer was written from; it is held back until verified.
                held: tuple[passages.Passage, ...] = ()
                screens: script_guard.Screens | None = None
                received = False
                try:
                    pending = prepared.compaction
                    if pending is not None:
                        # §8.6, before anything is classified or retrieved: both calls send
                        # the conversation this one is about to stand a summary in for, so
                        # shrinking it first is what keeps them cheap as well as correct.
                        prepared = await _racing(
                            self._compact(metered, prepared, pending, on_queued), interrupt
                        )
                    _check(interrupt)
                    decision = await _racing(
                        self.classify(metered, prepared, subscription, on_queued), interrupt
                    )
                    marks.classified_at = now()
                    grounding = await _racing(
                        self.ground(prepared, decision, metered.reservation.id), interrupt
                    )
                    marks.retrieved_at = now()
                    # The student's skills, then the router's for any category they left empty
                    # (§15.6) — applied to this answer's own call and to nothing else.
                    applied = skill_library.combine(
                        prepared.skills, skill_library.automatic(decision.skills, chat=True)
                    )
                    record.skills = skill_library.identifiers(applied)
                    prepared = replace(prepared, recalled=await self._recalled(prepared, decision))
                    # Off the event loop: a long conversation takes seconds to count.
                    assembled = await asyncio.to_thread(self.assemble, prepared, grounding, applied)
                    await self._record_preflight(prepared, assembled, grounding, decision)

                    # Set once retrieval has run, because the passage count is not knowable
                    # before it and every call this turn makes -- the router above
                    # included -- is labelled from here when the turn settles (§25.3).
                    metered.dimensions = TurnDimensions(
                        thread_depth=prepared.depth,
                        language=prepared.language.value,
                        passage_count=len(grounding.passages),
                        reasoning_level=self.effort(prepared.dial),
                    )

                    if record.skills:
                        yield await live.publish(streaming.skills(record.skills))
                    if research_suggestion_applies(
                        decision,
                        entitlements_for(subscription).deep_research,
                        self._metered.credits.settings.deep_research_suggest_threshold,
                    ):
                        # §12.2's auto-suggested door: the router's second threshold crossed and
                        # this tier can act on it, so the choice is surfaced rather than the
                        # tier-gated quota spent silently (`EventKind.DEEP_RESEARCH_SUGGESTED`).
                        yield await live.publish(streaming.deep_research_suggested())
                    if grounding.is_grounded:
                        yield await live.publish(
                            streaming.grounding(passage_count=len(grounding.passages))
                        )

                    request = InferenceRequest(
                        messages=assembled.messages,
                        purpose=Purpose.CHAT,
                        effort=self.effort(prepared.dial),
                    )
                    held = grounding.passages
                    screens = script_guard.screens(_written(prepared), assembled.messages)
                    marks.generation_started_at = now()
                    async for batch in _racing_batches(
                        metered.stream(request, on_queued=on_queued),
                        interrupt,
                        STREAM_BATCH_WINDOW.total_seconds(),
                    ):
                        received = True
                        for provided in batch:
                            # Marked on arrival rather than on release: a grounded turn's
                            # deltas are held until §10.12 has verified them, and the phase
                            # this records is the model's, not the verifier's.
                            if isinstance(provided, ReasoningDelta):
                                marks.first_reasoning_at = marks.first_reasoning_at or now()
                            elif isinstance(provided, ContentDelta):
                                marks.first_content_at = marks.first_content_at or now()
                        produced = [
                            event
                            for provided in screened(batch, screens)
                            for event in translate(provided, record)
                            if not (held and event.kind is streaming.EventKind.DELTA)
                        ]
                        for event in await live.publish_many(streaming.merged(produced)):
                            yield event

                    # The generation's own admission: the calls below are admitted too.
                    marks.admitted_at = metered.admitted_at
                    if screens is not None:
                        _check(interrupt)
                        produced = [
                            event
                            for provided in await _racing(
                                self._restored(metered, prepared, screens), interrupt
                            )
                            for event in translate(provided, record)
                            if not (held and event.kind is streaming.EventKind.DELTA)
                        ]
                        for event in await live.publish_many(produced):
                            yield event

                    if held:
                        _check(interrupt)
                        answer, verified = await _racing(
                            self._enforce(metered, prepared, assembled, grounding, record.answer),
                            interrupt,
                        )
                        record.content = [answer]
                        await self._record_citations(prepared, verified)
                        yield await live.publish(streaming.delta(answer))
                except _StoppedError:
                    stopped_by = interrupt.by if interrupt is not None else None
                    generation_started = marks.generation_started_at
                    if received and assembled is not None and generation_started is not None:
                        metered.record_interrupted(
                            Purpose.CHAT,
                            input_tokens=assembled.estimated_tokens,
                            output_tokens=count_text(
                                record.answer
                                + (record.trace or "")
                                + ("" if screens is None else screens.withheld)
                            ),
                            started=generation_started,
                            reasoning_level=self.effort(prepared.dial),
                        )
                    if held and record.answer:
                        # Never verified, so never released with its citation markers.
                        partial = citation_rules.strip_all(record.answer, held)
                        record.content = [partial]
                        yield await live.publish(streaming.delta(partial))

                # Inside the block, so a persistence failure releases the reservation
                # rather than charging for an answer no thread can read.
                marks.admitted_at = marks.admitted_at or metered.admitted_at
                await self._finish(
                    prepared, record, assembled, marks=marks, interrupted_by=stopped_by
                )
        except InferenceError as failure:
            # One symbol reaches both the durable column and the client, so the record and
            # what the student was told cannot drift apart. The exception's own type is
            # operational detail and travels in the log instead (§21.2, §26.3) — the
            # *diagnostic* half is `FailureCause`, which is Eulen's own closed vocabulary and
            # is what §25.3 can group by without either of them being handed the provider's
            # own error text.
            code, cause = failure_of(failure)
            marks.admitted_at = None if turn is None else turn.admitted_at
            if await self._fail(
                prepared,
                code,
                cause,
                detail=type(failure).__name__,
                marks=marks,
                facts=failure_facts(failure),
            ):
                for event in await self._end(live, subscription, streaming.error(code.value)):
                    yield event
            return
        except TurnSupersededError:
            logger.warning(
                "A turn finished after the sweeper had closed it; its result was discarded",
                extra={"generation_id": str(prepared.generation_id)},
            )
            return

        # After persistence, so the entries match what `GET /v1/threads/{id}` returns for the
        # message — and judged on the answer as released, which on a grounded turn is the
        # verified text rather than what streamed from the provider.
        judged = inline_diagrams(record.answer, max_characters=self._diagram_max_characters)
        if judged:
            yield await live.publish(streaming.diagrams(judged))

        if stopped_by is not None:
            for event in await self._end(
                live,
                subscription,
                streaming.stopped(
                    message_id=str(prepared.assistant_message_id), by=str(stopped_by)
                ),
            ):
                yield event
            return
        if truncated(record.finish_reason):
            # §18.5's output bound, reached — and the one thing that was missing was telling
            # anybody. The deltas above are the answer and they are not withdrawn; what this
            # says is that the model ran out of room rather than choosing to stop, so a client
            # can offer the rest instead of presenting an answer that merely ends. Emitted on
            # the `error` kind because it is already terminal, so a follower stops here
            # exactly as it would on `done` and no new event kind is introduced for it. The
            # turn is charged for what it generated: this was the student's dial's choice, and
            # `config/base.py` records the same rule for the cap itself.
            for event in await self._end(
                live, subscription, streaming.error(ErrorCode.OUTPUT_TRUNCATED.value)
            ):
                yield event
            return
        for event in await self._end(
            live, subscription, streaming.done(message_id=str(prepared.assistant_message_id))
        ):
            yield event

    async def _end(
        self, live: streaming.AnswerStream, subscription: Subscription, terminal: Event
    ) -> list[Event]:
        """Publish how this generation's stream ends: the budget it left the student (§18.8,
        `EventKind.BUDGET`), then `terminal`. After the turn has settled, so the budget counts
        what this turn was charged — or, for a turn that failed, that it was charged nothing."""
        budget = await remaining_budget(self._database, self._metered.credits, subscription)
        return await live.publish_many([terminal] if budget is None else [budget, terminal])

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

        **Every attempt's failures belong in that list, not only the last attempt's.** The
        first attempt's failures are the whole reason a regeneration happened, and keeping
        only the final attempt's spans hid them from §25.3 — the metric saw the corrected
        answer's clean citations and none of the evidence that the correction was needed. A
        span that *verified* in an attempt the student never saw is not kept: it is no claim
        the released answer makes, and a `verified` row is a source shown beneath the answer
        (`citations.withdrawn` drops it for the same reason). The released answer's spans
        come first and in its own order, because a row's place in this list is its `ordinal`
        — the order the thread reads its sources back in. A span is recorded once (`_span`).

        The regeneration is **platform cost** (§18.9 Group B): it is Eulen's own error rather
        than the student's request, so it is recorded as `CITATION_REGENERATION`, moves no
        bucket, and is made only while the student's absorbed budget can cover it.
        """
        failed: dict[tuple[uuid.UUID | None, str, int, int], citation_rules.Citation] = {}
        current = answer
        for attempt in range(1, MAX_CITATION_ATTEMPTS + 1):
            verification = await self._verify(current, grounding)
            citation_rules.log_outcome(verification, attempt=attempt)
            if verification.passed:
                recorded = {_span(citation): citation for citation in verification.citations}
                for span, citation in failed.items():
                    recorded.setdefault(span, citation)
                return citation_rules.strip_bare(current, grounding.passages), tuple(
                    recorded.values()
                )
            for citation in citation_rules.withdrawn(verification.citations):
                failed[_span(citation)] = citation
            if attempt == MAX_CITATION_ATTEMPTS:
                break
            correction = await asyncio.to_thread(
                citation_rules.corrective, verification.violations, grounding.passages
            )
            corrected = await self._regenerate(metered, prepared, assembled, current, correction)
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
        return citation_rules.strip_all(current, grounding.passages), tuple(failed.values())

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
        correction: str,
    ) -> str | None:
        """§10.12's single corrective regeneration, at Eulen's cost (§18.9 Group B).

        The failed answer and the correction are **appended** to the same assembled
        context (§9.4, §32.32), so the system prompt, region B and the whole conversation
        in front of them are read from the provider's cache — a regeneration re-pays for
        its own output and for nothing else.

        Returns `None` where the provider did not answer, where its answer carried nothing or
        stopped at the output bound (`answer_of`), or where the student's absorbed budget
        could not cover the call and it was not made (`AbsorbedBudgetExhaustedError`).
        A regeneration that did not happen is not a failed turn: the first answer still
        exists, and §10.12's terminal state — an explicitly uncited answer — is a better
        outcome than an error for a student who asked a question that was, in fact,
        answered.
        """
        request = InferenceRequest(
            messages=(
                *assembled.messages,
                WireMessage.assistant(answer),
                WireMessage.user(correction),
            ),
            purpose=Purpose.CHAT,
            effort=self.effort(prepared.dial),
        )
        try:
            completion = await metered.complete(
                request, absorbed=AbsorbedCause.CITATION_REGENERATION
            )
            corrected = answer_of(completion)
        except InferenceError:
            logger.warning(
                "Corrective regeneration failed; degrading to an uncited answer",
                exc_info=True,
                extra={"generation_id": str(prepared.generation_id)},
            )
            return None
        screens = script_guard.screens(_written(prepared), assembled.messages)
        if screens is None:
            return corrected
        return screens.answer.passed(corrected) + await script_guard.restored(
            screens.answer, self._rewriter(metered, prepared)
        )

    async def _restored(
        self, metered: MeteredTurn, prepared: Prepared, screens: script_guard.Screens
    ) -> list[StreamEvent]:
        """What `screens` held back once the stream has ended, as the events that release it:
        the thinking's rest, then the answer's, each with its stray Chinese written again
        (`script_guard.restored`)."""
        rewrite = self._rewriter(metered, prepared)
        thinking = await script_guard.restored(screens.thinking, rewrite)
        answer = await script_guard.restored(screens.answer, rewrite)
        if screens.thinking.held or screens.answer.held:
            logger.warning(
                "Chinese characters this turn was not given were held back from what it wrote",
                extra={
                    "generation_id": str(prepared.generation_id),
                    "in_answer": bool(screens.answer.held),
                    "in_thinking": bool(screens.thinking.held),
                },
            )
        return [
            *([ReasoningDelta(thinking)] if thinking else []),
            *([ContentDelta(answer)] if answer else []),
        ]

    def _rewriter(self, metered: MeteredTurn, prepared: Prepared) -> script_guard.Rewrite:
        """The call that writes a passage of this turn's answer again without its stray Chinese
        (`script_guard.rewriter`), told what the person asked and not, in a shared thread, who
        they are. The turn's own cost, like its other calls (§18.9)."""
        return script_guard.rewriter(
            metered.complete,
            prepared.words,
            self._metered.client.levels,
        )

    # ------------------------------------------------------------------ persistence ---

    async def _begin(self, generation_id: uuid.UUID, reservation_id: uuid.UUID) -> None:
        """Mark the generation streaming and record what it was admitted against.

        Only a generation still `queued` or `streaming` — one the sweeper has not already
        closed — so a late start can never resurrect a turn its student was told failed.
        """
        async with self._database.session() as session:
            claimed = await session.execute(
                update(Generation)
                .where(
                    Generation.id == generation_id,
                    Generation.status.in_((GenerationStatus.QUEUED, GenerationStatus.STREAMING)),
                )
                .values(status=GenerationStatus.STREAMING, reservation_id=reservation_id)
                .returning(Generation.id)
            )
            if claimed.scalars().first() is None:
                raise TurnSupersededError(str(generation_id))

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

        `ordinal` is the span's position in `checked`, which is the order the released
        answer's markers appear in, then any earlier attempt's failures (`_enforce`) — the
        one thing `created_at` cannot express, since every row here is written in one
        transaction.
        """
        if not checked:
            return
        async with self._database.session() as session:
            service.record_citations(session, prepared.assistant_message_id, checked)
            await session.flush()

    async def _finish(
        self,
        prepared: Prepared,
        record: TurnRecord,
        assembled: assembly.Assembly | None,
        *,
        marks: Marks | None = None,
        interrupted_by: uuid.UUID | None = None,
    ) -> None:
        """Persist the answer — whole, or as far as it got — and reconcile the estimate
        (§7.5, §8.7, §7.9).

        §7.5: "On completion, assembled content is written to `messages`." That write is
        what makes the Redis stream a buffer rather than the record — a client that
        reattaches after the stream has expired reads the message instead.

        **Claimed, not assumed.** The generation moves out of `streaming` only if it is
        still there. The stalled-turn sweeper may have closed it already — having heard
        nothing from this worker for longer than a live one ever goes quiet — and then its
        record stands and this one is discarded (`TurnSupersededError`), so a student is
        never told one outcome and charged for another.

        A departed participant's snapshot copy of this answer (§16.5.1) is completed in the
        same transaction: it was their turn, and the work is theirs. The thread's lock is taken
        first, as a departure takes it, so the copy is made either before the answer is
        written and completed here, or after it and whole.

        **The status is read from the provider's own finish reason**, which is the one thing
        that separates a turn the model chose to end from a turn it ran out of room on
        (§18.5). Both were `complete`; a `length` stop is now `truncated`, so §25.3 can count
        how often students hit the bound and a client can say so rather than presenting an
        answer that simply stops.

        **`marks` is where §25.3's latency is written**, and it is optional because a caller
        that runs a generation outside a turn — the evaluation harnesses do — has no queue,
        classification or descent to report. An absent mark is written null, which is the
        truth about a turn whose phase was never reached.
        """
        status = (
            GenerationStatus.CANCELLED
            if interrupted_by is not None
            else GenerationStatus.TRUNCATED
            if truncated(record.finish_reason)
            else GenerationStatus.COMPLETE
        )
        finished_at = now()
        async with self._database.session() as session:
            await service.hold(session, prepared.thread.id)
            claimed = await session.execute(
                update(Generation)
                .where(
                    Generation.id == prepared.generation_id,
                    Generation.status == GenerationStatus.STREAMING,
                )
                .values(
                    status=status,
                    interrupted_by_user_id=interrupted_by,
                    usage_input_tokens=record.usage_input if interrupted_by is None else None,
                    usage_cached_input_tokens=record.usage_cached
                    if interrupted_by is None
                    else None,
                    usage_output_tokens=record.usage_output if interrupted_by is None else None,
                    usage_reasoning_tokens=record.usage_reasoning,
                    provider_request_id=record.provider_request_id,
                    finish_reason=record.finish_reason,
                    queued_at=None if marks is None else marks.queued_at,
                    classified_at=None if marks is None else marks.classified_at,
                    retrieved_at=None if marks is None else marks.retrieved_at,
                    generation_started_at=None if marks is None else marks.generation_started_at,
                    admitted_at=None if marks is None else marks.admitted_at,
                    first_reasoning_at=None if marks is None else marks.first_reasoning_at,
                    first_content_at=None if marks is None else marks.first_content_at,
                    finished_at=finished_at,
                )
                .returning(Generation.id)
            )
            if claimed.scalars().first() is None:
                raise TurnSupersededError(str(prepared.generation_id))
            message = await session.get(MessageRow, prepared.assistant_message_id)
            if message is not None:
                message.content = record.answer
                message.reasoning_content = record.trace
                message.skills = list(record.skills)
                # An answer stopped before any word was written drew on nothing a student can read.
                message.memory_ids = (
                    referenced_memories(prepared, assembled) if record.answer else []
                )
                await session.flush()
                await service.complete_copies(session, message)

        # §18.5's bound is a *request*, and the route does not always honour it. Measured:
        # `eval/thinking/runs/primary.jsonl` holds a `low`-effort turn that reported 17,007
        # output tokens against the 16,000 this backend sent, with `finish_reason` absent and
        # an answer that ends normally — so the model was not cut off by the bound, it went
        # past it. The worst-case cost bound is sized from that cap
        # (`accounts/pricing/bounds`), so an overrun is the one thing §18.5's arithmetic
        # cannot absorb, and until now nothing recorded that it had happened.
        effort = self.effort(prepared.dial)
        cap = self._metered.client.max_output_tokens(effort)
        if record.usage_output > cap:
            logger.warning(
                "The provider returned more output than the bound this turn sent",
                extra={
                    "generation_id": str(prepared.generation_id),
                    "output_tokens": record.usage_output,
                    "max_output_tokens": cap,
                    "reasoning_effort": effort,
                },
            )

        # §8.7, on every generation that reported usage: a drifting estimator silently
        # corrupts both the context budget and the credit model, so the comparison is not
        # sampled. An interrupted stream reported none, so there is nothing to compare.
        if assembled is not None and (record.usage_input or record.usage_cached):
            reconcile(
                estimated=assembled.estimated_tokens,
                actual=record.usage_input + record.usage_cached,
            )

    async def _fail(
        self,
        prepared: Prepared,
        code: ErrorCode,
        cause: FailureCause,
        *,
        detail: str,
        marks: Marks | None = None,
        facts: Mapping[str, Any] | None = None,
    ) -> bool:
        """Record a generation that ended on a failure, after admission (§20.5, §26.3).

        **`code` is §26.3's typed vocabulary — the same code the client is told.** This
        column is read as a product-level outcome (§25.3's monitoring), so a Python class
        name would be wrong in three ways at once: it discloses an internal wherever the
        value is ever surfaced (§21.2), it changes meaning under an ordinary rename with
        nothing failing to say so, and it cannot be compared against the typed codes the
        rest of the column holds. The parameter is `ErrorCode` rather than `str` so that
        is enforced at the type level rather than remembered.

        **`cause` is the diagnostic beside it**, and both come from `failure_of` so the two
        cannot disagree about one failure. It is a closed Eulen-owned vocabulary rather than
        the provider's own text: a rejection, a timeout, a `5xx` and a dead connection were
        one value before it, which is why the failed turns of `eval/thinking/runs` had to be
        explained from a prose report.

        `detail` is what neither column may hold — which `InferenceError` it actually was —
        and belongs in the structured log, where a timeout and a credential failure need
        telling apart and where §4.6's retention is the right place for it.

        **`facts` are what the provider said about it** (`inference.client.failure_facts`):
        the status, the classified refusal cause, the provider's own request id, and any
        `Retry-After`. Same reasoning as `cause`, one level further in — they are the only
        way an incident on the provider's side can be traced back to their records, and the
        production run that motivated them had none of them kept (`eval/thinking/REPORT.md`
        §4a).

        Claimed like `_finish`, and returns whether it won: a generation the sweeper
        already closed has already told its client why. What it had streamed is not kept, as it
        is not charged for, so the empty answer is hidden with it (`service.hide_unanswered`).
        """
        async with self._database.session() as session:
            await service.hold(session, prepared.thread.id)
            claimed = await session.execute(
                update(Generation)
                .where(
                    Generation.id == prepared.generation_id,
                    Generation.status == GenerationStatus.STREAMING,
                )
                .values(
                    status=GenerationStatus.FAILED,
                    error_code=code.value,
                    failure_cause=cause,
                    queued_at=None if marks is None else marks.queued_at,
                    classified_at=None if marks is None else marks.classified_at,
                    retrieved_at=None if marks is None else marks.retrieved_at,
                    generation_started_at=None if marks is None else marks.generation_started_at,
                    admitted_at=None if marks is None else marks.admitted_at,
                    first_reasoning_at=None if marks is None else marks.first_reasoning_at,
                    first_content_at=None if marks is None else marks.first_content_at,
                    finished_at=now(),
                )
                .returning(Generation.id)
            )
            won = claimed.scalars().first() is not None
            if won:
                await service.hide_unanswered(session, prepared.assistant_message_id, now())
        logger.info(
            "Generation failed; the reservation was released",
            extra={
                "generation_id": str(prepared.generation_id),
                "cause": detail,
                "failure_cause": cause.value,
                "error_code": code.value,
                **(facts or {}),
            },
        )
        return won


def _span(citation: citation_rules.Citation) -> tuple[uuid.UUID | None, str, int, int]:
    """A checked span's identity: the same words at the same place in the same chunk.

    `verify` is a deterministic substring test, so two checks of one span carry the same
    outcome, and a second row for it would count it twice.
    """
    return (citation.chunk_id, citation.quote, citation.char_start, citation.char_end)


def _written(prepared: Prepared) -> str:
    """What the people in `prepared`'s conversation wrote themselves: their earlier messages
    and this one, without a shared thread's mark of who sent each. The profile, the memories
    and the rest of what a turn is given reach the model in messages of the same role and are
    not their words (`script_guard.screens`)."""
    return script_guard.asked((*prepared.history, WireMessage.user(prepared.words)))


def _check(interrupt: Interrupt | None) -> None:
    if interrupt is not None and interrupt.requested:
        raise _StoppedError


async def _racing[T](work: Awaitable[T], interrupt: Interrupt | None) -> T:
    """`work`, abandoned the moment `interrupt` fires (§7.9).

    Raced rather than checked afterwards, because the waits inside a turn are the long
    part — a classification queued behind §20.2's admission, a retrieval descent against a
    slow source — and a Stop that took effect only once they finished would not be one.
    """
    if interrupt is None:
        return await work
    task = asyncio.ensure_future(work)
    stop = asyncio.ensure_future(interrupt.wait())
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        # The turn itself is being cancelled — its worker shutting down. The work must not
        # outlive it, still holding an admission lease and a provider connection.
        task.cancel()
        raise
    finally:
        stop.cancel()
    if task.done():
        return task.result()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    raise _StoppedError


_END: Final = object()
"""What `_racing_batches`'s pump hands over once the provider stream has ended."""

STREAM_BATCH_WINDOW: Final = timedelta(milliseconds=100)
"""How long the answer's first event in a batch waits for the ones behind it (§7.5).

A provider stream arrives one token at a time, and mirroring each to Redis and the client
separately cost two round trips per token — under load, the work that kept both interactive
workers on a full core and left 40 to 69 of the 200 provider slots held but idle
(`eval/launch/capacity_sim/REPORT.md` §4.2). A tenth of a second is below what a reader can
see in text appearing, and at the measured ~43 tokens a second it carries four or five
tokens per write instead of one."""

_BATCH_BUFFER: Final = 4096
"""How many provider events the pump may run ahead of the turn — far more than one window
ever holds, and still a bound, so a stalled consumer pauses the stream rather than growing a
buffer without limit."""


async def _racing_batches[T](
    events: AsyncIterator[T], interrupt: Interrupt | None, window: float
) -> AsyncGenerator[list[T]]:
    """A provider stream in batches of `window` seconds, abandoned the moment `interrupt`
    fires (§7.9).

    Each batch starts with the next event and holds everything that arrived in the `window`
    after it, so the first token of a burst waits at most `window` and a quiet stream is
    never held back waiting for more.

    **One task drives the stream from its first event to its last** (`pump`), and the turn
    races the interrupt against that task. One task owns the provider generator, so the
    connection is opened and closed in the same place — abandoning the pump closes it from
    the task that opened it — and no two tasks can step the same `anext` concurrently.
    Driving each `anext` in a task of its own would spread an async generator's state and
    its finalisation across whichever task happened to be scheduled.

    Abandoning it closes it, in the task that opened it: the provider connection is
    dropped, which is what stops the model generating tokens nobody will read, and §20.2's
    admission lease is returned by the stream's own unwinding.
    """
    received: asyncio.Queue[object] = asyncio.Queue(maxsize=_BATCH_BUFFER)

    async def pump() -> None:
        try:
            async for event in events:
                await received.put(event)
            await received.put(_END)
        finally:
            closer = getattr(events, "aclose", None)
            if closer is not None:
                await closer()

    pumping = asyncio.ensure_future(pump())
    try:
        while True:
            _check(interrupt)
            first = await _racing(_next_pumped(received, pumping), interrupt)
            if first is _END:
                return
            await _racing(asyncio.sleep(window), interrupt)
            batch = [cast(T, first)]
            ended = False
            while not received.empty():
                item = received.get_nowait()
                if item is _END:
                    ended = True
                    break
                batch.append(cast(T, item))
            # A stream that failed during the window is reported on the next pass, by
            # `_next_pumped`, after what it did deliver has been yielded and kept.
            yield batch
            if ended:
                return
    finally:
        pumping.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pumping


async def _next_pumped(received: asyncio.Queue[object], pumping: asyncio.Future[None]) -> object:
    """The pump's next event — or, where the stream failed, the stream's own error."""
    getting = asyncio.ensure_future(received.get())
    either: set[asyncio.Future[Any]] = {getting, pumping}
    try:
        await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        getting.cancel()
        raise
    if getting.done():
        return getting.result()
    getting.cancel()
    pumping.result()
    # The pump finished cleanly before this read began: its end marker is waiting.
    return await received.get()


async def remaining_budget(
    database: Database, metering: CreditService, subscription: Subscription
) -> Event | None:
    """§18.8's `budget` event for `subscription`'s student, as of now; `None` where it cannot
    be read.

    Read in a session of its own, once whatever the generation charged or returned has
    committed, so it counts this generation. **It can never cost a stream its end**: a budget
    that cannot be read — Redis briefly unreachable, say — is logged and left out, the
    terminal event is sent as it would have been, and `GET /v1/usage` answers the same
    question whenever the client next asks.
    """
    try:
        async with database.session() as session:
            snapshot = await usage_snapshot(metering, session, subscription, now())
    except Exception:
        logger.warning(
            "The remaining budget could not be read; the stream ends without it", exc_info=True
        )
        return None
    return streaming.budget(snapshot.model_dump(mode="json"))


def now() -> datetime:
    return datetime.now(UTC)
