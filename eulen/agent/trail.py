"""A Deep Research run's activity trail: what its student is shown while it works (§12.3).

A run takes minutes, and a count of rounds tells a student nothing about what is happening in
them. The trail is the run's work in the student's terms: the sub-questions it set, each search
as it is made, each source it read, a sentence as each part of the work ends, and the moment it
starts writing. Every step is published on the run's own stream as it happens
(`EventKind.RESEARCH_TRAIL`) and kept, so a page opened later reads the same steps
(`GET /v1/deep-research/{id}/trail`).

## What a step may say

Only what the student would see anyway or what was written for them (§26.3): the sub-questions
in the plan's own words, a search's query, a source's title — the same title its citation shows
(`chat.service.citations_for`) — the sentence a task's note wrote for the student
(`findings.Note.summary`), and where each sub-question stands. Never a prompt, a model's
reasoning, a model or provider, a tool's name, a budget, a score or an internal identifier. Copy
around the facts is the client's, in the student's language.

**A source step is a document the run read into its evidence**: a passage of it was shown to a
task, which makes it part of the bibliography the report is written from and cited against
(`research_tools.ResearchBudget.gathered`) — never a search hit nobody read. Each document is
named once a run, however many passages of it were read and by however many tasks.

**Who may read it.** Reading and following a run by id are its student's alone (§12.3), so the
trail is too: the same rule `GET /v1/deep-research/{id}` applies. The rest of a shared thread
sees the run's progress on the thread's activity stream and its report in the thread, as before.

## Order, grouping and bounds

`seq` gives every step a position, one higher than the last — resets included, so positions are
contiguous — in the order an executor publishes them: each batch of steps is written and
published under one lock. A run has one executor at a time, but one that has been replaced may
still publish a step it wrote before it lost the run; that copy's position is lower than anything
its successor publishes, so a client that applies only the next position, ignores lower ones and
re-reads the trail on a jump (`DeepResearchTrailResponse`) holds exactly the stored trail. Tasks
run at once, so their steps
interleave in time; each carries `sub_question_id`, the sub-question it served, for a client to
group by. A run's trail is bounded by its own allowances: one plan step a round at most
(`deep_research_batch_ceiling` rounds), one search step per search (`deep_research_query_budget`),
one source step per document read (at most `deep_research_search_result_budget`, which counts
passages), one note per task that ran (at most `findings.TASKS_PER_ROUND` a round) and one
writing step —
`4 * ceiling + queries + results + 1` in all, 63 at the defaults. Work a resumed run redoes
replaces its steps rather than adding to them (below), so the read returns the trail whole.

## When a run resumes

A round is only checkpointed when it ends, so a run resumed after a crash or a lost lease redoes
the round it was in. Its steps would otherwise appear twice, so the checkpoint records the last
position its state covers (`RunCheckpoint.trail_seq`), and the resuming claim deletes every step
after it in the claim's own transaction and publishes `EventKind.RESEARCH_TRAIL_RESET`, which
tells a live client to drop the same steps, offered to the stream a few times before it is given
up on. Positions are never reused (`DeepResearchRun.trail_seq`), so the reset, the steps it drops
and the steps that replace them stay in one order; a reset that was never published shows a
client a jump in positions, and the trail it then reads is already rewound.

**`sub_question_id` is null** for a plan, the writing step, and any task that took the question as
a whole: every task of a run whose plan could not be made, and, in a planned run, a round with
nothing left to plan (`deep_research._set_tasks`). Such a task's findings can change where every
sub-question stands, so every note carries `states`, where each listed sub-question stands once
its round is counted.

**A step that cannot be written is not the run's failure.** The trail is the student's view of the
work, not the work: a write that fails is logged, gives out no position, and the research goes
on, exactly as a progress event that cannot be published is. A lost lease is the exception — it
is the run's to stop on, and nothing is written after it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.agent import runs
from eulen.agent.checkpoint import RunCheckpoint
from eulen.agent.models import DeepResearchRun, DeepResearchStatus, DeepResearchTrailItem
from eulen.chat.streaming import (
    Event,
    GenerationStream,
    delta,
    research_trail,
    research_trail_reset,
)
from eulen.data.engine import Database
from eulen.knowledge.passages import Passage

logger = logging.getLogger(__name__)


class TrailKind(StrEnum):
    """What one step of the trail is. May grow: a client ignores a kind it does not know."""

    PLAN = "plan"
    """The sub-questions the run set — all of them before the first round, and those a later
    plan added before the round that takes them up."""

    SEARCHING = "searching"
    SOURCE = "source"
    NOTE = "note"
    WRITING = "writing"


class SubQuestionState(StrEnum):
    """Where a sub-question stands once a task that served it has ended, computed from the
    findings the run kept (`findings.assess`), never asked of a model.

    May grow, like `TrailKind`."""

    SUPPORTED = "supported"
    """At least one finding, quoted word for word from a source, supports it."""

    OPEN = "open"
    """Nothing supports it yet, and the run may look into it again."""

    UNRESOLVED = "unresolved"
    """Nothing supports it after the looks it is owed (`findings.ATTEMPTS_PER_ANGLE`): the report
    will say it could not be established."""


class TrailSubQuestion(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    """Stable for the run: what every step that served this sub-question carries as
    `sub_question_id`."""

    text: str


class _Step(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    seq: int
    """The step's position in the run's trail: one higher than the step or reset before it. Gaps
    in a read's `items` are positions a resumed run dropped, and the reset that dropped them."""

    round: int
    """The research round the step belongs to, from 1. A plan's is the round it plans; the
    writing step's is how many rounds the run finished, which is 0 for a run the student's
    cost ceiling had no room to research in."""

    sub_question_id: str | None
    """The sub-question the step served, or null for one that served the question as a whole or
    no single sub-question (a plan, the writing step)."""


class PlanStep(_Step):
    kind: Literal["plan"] = "plan"
    sub_questions: tuple[TrailSubQuestion, ...]


class SearchingStep(_Step):
    kind: Literal["searching"] = "searching"
    query: str
    """What the run searched for, as it asked."""


class SourceStep(_Step):
    kind: Literal["source"] = "source"
    title: str
    """The document's title, as its citations name it."""


class NoteStep(_Step):
    kind: Literal["note"] = "note"
    text: str | None
    """One sentence for the student, in the language of their question, on what this part of the
    work established — or null wherever it could claim more than the run checked: the task kept no
    finding, a line of its note failed the quotation check, a kept finding states a figure its
    source does not, the sentence reads as an account of how the work was done, or the task could
    not finish. The client then says, in its own words, what `state` says."""

    state: SubQuestionState | None
    """Where this step's sub-question stands now, or null for a task that took the question as a
    whole."""

    states: dict[str, SubQuestionState]
    """Where every sub-question the trail has listed stands once this note's round is counted,
    by `sub_question_id`. A task on the question as a whole can move any of them, and nothing
    else would say so; a client sets every row it holds from this map. Empty when the trail has
    listed none (a run whose plan could not be made)."""


class WritingStep(_Step):
    kind: Literal["writing"] = "writing"


TrailItem = Annotated[
    PlanStep | SearchingStep | SourceStep | NoteStep | WritingStep, Field(discriminator="kind")
]
_ITEM: Final[TypeAdapter[TrailItem]] = TypeAdapter(TrailItem)


class DeepResearchTrailResponse(BaseModel):
    """`GET /v1/deep-research/{id}/trail`: the run's trail so far, in order, and where it stands.

    **Following it live from here.** Read `GET /v1/deep-research/{id}/stream` from its beginning
    (without `Last-Event-ID`) and keep `high`, starting at `last_seq`. For every `research_trail`
    and `research_trail_reset` event: ignore it if its `seq` is at most `high` (it is in `items`,
    was dropped before this read, or is a late copy from an executor that has since been
    replaced); apply it and set `high` to its `seq` if its `seq` is `high + 1`; and if its `seq`
    is greater than `high + 1`, a step was never published — read this again and carry on from
    its `last_seq`. While that read is in flight, hold the events that arrive and then apply
    them by the same rule against the new `last_seq`; and read once more when the run ends
    (`done`, `stopped` or `error`) to settle what the stream may not have carried. Positions are
    contiguous across steps and resets, so that rule leaves the client holding exactly the
    stored trail.

    **The report.** Its `delta`s arrive after it is delivered and before `done`, but a stream is
    a courtesy: on `done`, the message `done` names is the report, and the deltas before it may
    be missing or partial."""

    model_config = ConfigDict(frozen=True)

    run_id: uuid.UUID
    status: DeepResearchStatus
    items: tuple[TrailItem, ...]
    last_seq: int
    """The highest position this read accounts for."""


_KINDS: Final = frozenset(kind.value for kind in TrailKind)
_STATES: Final = frozenset(state.value for state in SubQuestionState)


def describe(row: DeepResearchTrailItem) -> TrailItem | None:
    """A stored step as a client is given it, or `None` for a kind this release does not know.

    A state this release does not know — written by a later one it was rolled back from — is
    read as unknown (`null`, or left out of `states`) rather than failing the read."""
    if row.kind not in _KINDS:
        return None
    data = dict(row.data)
    if row.kind == TrailKind.NOTE:
        if data.get("state") not in _STATES:
            data["state"] = None
        states = data.get("states")
        data["states"] = (
            {key: value for key, value in states.items() if value in _STATES}
            if isinstance(states, dict)
            else {}
        )
    try:
        return _ITEM.validate_python(
            {
                **data,
                "id": row.id,
                "seq": row.seq,
                "round": row.round,
                "kind": row.kind,
                "sub_question_id": _sub_question_id(row.sub_question),
            }
        )
    except ValidationError:
        logger.warning(
            "A stored step of a run's trail cannot be read; it is left out",
            exc_info=True,
            extra={"deep_research_run_id": str(row.run_id), "trail_seq": row.seq},
        )
        return None


def _sub_question_id(number: int | None) -> str | None:
    return str(number) if number else None


async def snapshot(session: AsyncSession, run: DeepResearchRun) -> DeepResearchTrailResponse:
    """The run's trail as it stands, for its own student (see `DeepResearchTrailResponse`).

    The run's position is read before its steps, so a step written between the two reads is in
    `items` and `last_seq` accounts for it too: nothing the read returns arrives again."""
    issued = run.trail_seq
    rows = await session.execute(
        select(DeepResearchTrailItem)
        .where(DeepResearchTrailItem.run_id == run.id)
        .order_by(DeepResearchTrailItem.seq)
    )
    stored = rows.scalars().all()
    items = tuple(item for row in stored if (item := describe(row)) is not None)
    return DeepResearchTrailResponse(
        run_id=run.id,
        status=run.status,
        items=items,
        last_seq=last_position(issued, [row.seq for row in stored]),
    )


async def rewind(session: AsyncSession, run: DeepResearchRun, covered: int) -> Event | None:
    """Drop the steps after `covered`, the last position the run's checkpoint accounts for, and
    return the reset that tells a live client to drop them too — or `None` where there are none.

    In the resuming claim's transaction, under its row lock (`deep_research._claim`): the work
    those steps described is about to be redone, and would otherwise be shown twice. A claim that
    committed its reset and then stopped before publishing it leaves the run's position past
    `covered`, so the next claim issues a reset of its own — a later one, which a client applies
    instead."""
    if run.trail_seq <= covered:
        return None
    await session.execute(
        delete(DeepResearchTrailItem).where(
            DeepResearchTrailItem.run_id == run.id, DeepResearchTrailItem.seq > covered
        )
    )
    run.trail_seq += 1
    return research_trail_reset(seq=run.trail_seq, after_seq=covered)


@dataclass(frozen=True, slots=True)
class Known:
    """What a resumed run's trail has already named: the documents of its sources, so none is
    named twice, and the sub-questions its plans listed, which a note's `states` covers."""

    documents: set[uuid.UUID]
    sub_questions: set[int]


async def known(session: AsyncSession, run_id: uuid.UUID) -> Known:
    rows = await session.execute(
        select(
            DeepResearchTrailItem.kind,
            DeepResearchTrailItem.document_id,
            DeepResearchTrailItem.data,
        ).where(
            DeepResearchTrailItem.run_id == run_id,
            DeepResearchTrailItem.kind.in_((TrailKind.SOURCE.value, TrailKind.PLAN.value)),
        )
    )
    documents: set[uuid.UUID] = set()
    sub_questions: set[int] = set()
    for kind, document_id, data in rows.tuples().all():
        if kind == TrailKind.SOURCE.value and document_id is not None:
            documents.add(document_id)
        elif kind == TrailKind.PLAN.value:
            listed_ones = data.get("sub_questions")
            for listed in listed_ones if isinstance(listed_ones, list) else []:
                if isinstance(listed, dict) and str(listed.get("id", "")).isdecimal():
                    sub_questions.add(int(listed["id"]))
    return Known(documents=documents, sub_questions=sub_questions)


Lock = Callable[[AsyncSession], Awaitable[DeepResearchRun]]
"""The run, row-locked and proved still this executor's (`deep_research._Execution._lock`)."""

PUBLISH_ATTEMPTS: Final = 3
"""How often a trail event is offered to the stream before it is given up on and logged. A
client that misses one sees the next position jump and reads the trail again."""

PUBLISH_BACKOFF_SECONDS: Final = 0.2


class StepLog:
    """What every activity trail shares — a Deep Research run's (`TrailWriter`) and a Council
    session's (`council_trail`): one executor's steps reach the stream in the order of their
    positions, and each is offered to it a few times.

    A writer takes `ordered()` from before it gives out positions until it has published them,
    so steps written at once by tasks running together reach the stream in position order."""

    def __init__(
        self, stream: GenerationStream, stream_id: uuid.UUID, *, failure: str, extra: dict[str, str]
    ) -> None:
        self._stream = stream
        self._stream_id = stream_id
        self._failure = failure
        self._extra = extra
        self._order = asyncio.Lock()

    @asynccontextmanager
    async def ordered(self) -> AsyncIterator[None]:
        async with self._order:
            yield

    async def publish(self, events: Sequence[Event]) -> None:
        """Offer `events` to the stream, in order, up to `PUBLISH_ATTEMPTS` times. A courtesy like
        every stream event: the rows already say the same, and a client that misses one notices
        the gap in positions and reads them."""
        for attempt in range(1, PUBLISH_ATTEMPTS + 1):
            try:
                await self._stream.publish_many(str(self._stream_id), list(events))
                return
            except Exception:
                if attempt == PUBLISH_ATTEMPTS:
                    logger.warning(self._failure, exc_info=True, extra=self._extra)
                    return
                await asyncio.sleep(PUBLISH_BACKOFF_SECONDS * attempt)


def last_position(issued: int, stored: Sequence[int]) -> int:
    """The highest position a trail's read accounts for: what its owner has given out, read
    before its steps, or the highest step read, whichever is later — so nothing the read returns
    arrives again."""
    return max([issued, *stored])


DELIVERED_FRAGMENT_CHARACTERS: Final = 400
"""About how much of a delivered answer one `delta` carries: a fragment ends at the first
whitespace after this many characters, so no word is split between two."""


def fragments(text: str) -> list[str]:
    """`text` in `delta`-sized pieces that join back into exactly `text`."""
    pieces: list[str] = []
    start = 0
    while start < len(text):
        end = start + DELIVERED_FRAGMENT_CHARACTERS
        while end < len(text) and not text[end].isspace():
            end += 1
        pieces.append(text[start:end])
        start = end
    return pieces


async def stream_delivered(
    stream: GenerationStream,
    stream_id: uuid.UUID,
    text: str,
    *,
    failure: str,
    extra: dict[str, str],
) -> None:
    """A delivered answer — a Deep Research report, a Council answer — on its job's own stream,
    as `delta`s ahead of its `done`.

    Only once its delivery is committed, so no fragment can be of an answer that is then
    corrected or withheld (`EventKind.DELTA`). One round trip. A courtesy like the rest of the
    stream — the message already holds the answer, and a client that missed the fragments reads
    it there."""
    try:
        await stream.publish_many(str(stream_id), [delta(piece) for piece in fragments(text)])
    except Exception:
        logger.warning(failure, exc_info=True, extra=extra)


@dataclass(frozen=True, slots=True)
class _Pending:
    kind: TrailKind
    round_number: int
    sub_question: int | None
    data: dict[str, Any]
    document_id: uuid.UUID | None = None


class TrailWriter:
    """One executor's writer of its run's trail: each batch of steps one short transaction fenced
    by the lease, then published, one batch at a time so positions and the stream agree."""

    def __init__(
        self,
        *,
        database: Database,
        stream: GenerationStream,
        run_id: uuid.UUID,
        lock: Lock,
        checkpoint: RunCheckpoint,
        known: Known,
    ) -> None:
        self._database = database
        self._run_id = run_id
        self._lock = lock
        self._checkpoint = checkpoint
        self._documents = known.documents
        self._listed = known.sub_questions
        self._log = StepLog(
            stream,
            run_id,
            failure="A run's trail could not be published; its rows say it",
            extra={"deep_research_run_id": str(run_id)},
        )

    async def publish(self, events: Sequence[Event]) -> None:
        """Offer `events` to the run's stream (`StepLog.publish`); a client that misses one
        notices the gap in positions and reads them (`DeepResearchTrailResponse`)."""
        await self._log.publish(events)

    async def plan(self, round_number: int, sub_questions: Sequence[tuple[int, str]]) -> None:
        if not sub_questions:
            return
        written = await self._add(
            [
                _Pending(
                    TrailKind.PLAN,
                    round_number,
                    None,
                    {
                        "sub_questions": [
                            {"id": _sub_question_id(number), "text": text}
                            for number, text in sub_questions
                        ]
                    },
                )
            ]
        )
        if written:
            # Only a plan the trail holds lists its sub-questions for a note's `states`.
            self._listed.update(number for number, _ in sub_questions)

    async def searching(self, round_number: int, sub_question: int, queries: Sequence[str]) -> None:
        await self._add(
            [
                _Pending(
                    TrailKind.SEARCHING, round_number, sub_question, {"query": " ".join(q.split())}
                )
                for q in queries
            ]
        )

    async def sources(
        self, round_number: int, sub_question: int, passages: Sequence[Passage]
    ) -> None:
        await self._add(
            [
                _Pending(
                    TrailKind.SOURCE,
                    round_number,
                    sub_question,
                    {"title": passage.document_title},
                    document_id=passage.document_id,
                )
                for passage in passages
            ]
        )

    async def notes(
        self,
        round_number: int,
        notes: Sequence[tuple[int, str | None, SubQuestionState | None]],
        states: dict[int, SubQuestionState],
    ) -> None:
        """One note per task of a round — its sub-question, its sentence and its state — each
        carrying where every listed sub-question stands now."""
        listed = {
            _sub_question_id(number): state.value
            for number, state in sorted(states.items())
            if number in self._listed
        }
        await self._add(
            [
                _Pending(
                    TrailKind.NOTE,
                    round_number,
                    sub_question,
                    {
                        "text": text,
                        "state": state.value if state is not None else None,
                        "states": listed,
                    },
                )
                for sub_question, text, state in notes
            ]
        )

    async def writing(self, round_number: int) -> None:
        await self._add([_Pending(TrailKind.WRITING, round_number, None, {})])

    def for_task(self, round_number: int, sub_question: int) -> TaskTrail:
        return TaskTrail(self, round_number, sub_question)

    async def _add(self, steps: Sequence[_Pending]) -> bool:
        """Write `steps` in one transaction under the run's row lock, then publish them together.

        Under one lock from the write to the publish, so this executor's steps reach the stream
        in the order of their positions however many tasks write at once. A lost lease is raised
        before anything is written; any other failure writes nothing, gives out no position, and
        is logged rather than ending the research. Returns whether anything was written."""
        async with self._log.ordered():
            pending: list[_Pending] = []
            documents: set[uuid.UUID] = set()
            for step in steps:
                if step.document_id is not None:
                    if step.document_id in self._documents or step.document_id in documents:
                        continue
                    documents.add(step.document_id)
                pending.append(step)
            if not pending:
                return False
            try:
                async with self._database.session() as session:
                    run = await self._lock(session)
                    rows: list[DeepResearchTrailItem] = []
                    for step in pending:
                        run.trail_seq += 1
                        rows.append(
                            DeepResearchTrailItem(
                                run_id=self._run_id,
                                seq=run.trail_seq,
                                round=step.round_number,
                                kind=step.kind.value,
                                sub_question=step.sub_question or None,
                                document_id=step.document_id,
                                data=step.data,
                            )
                        )
                    session.add_all(rows)
                    await session.flush()
                    items = [describe(row) for row in rows]
            except runs.LeaseLostError:
                raise
            except Exception:
                logger.warning(
                    "Steps of a run's trail could not be written; the run goes on",
                    exc_info=True,
                    extra={
                        "deep_research_run_id": str(self._run_id),
                        "trail_kind": pending[0].kind.value,
                    },
                )
                return False
            written = [item for item in items if item is not None]
            self._checkpoint.trail_seq = rows[-1].seq
            self._documents.update(documents)
            await self.publish([research_trail(item.model_dump(mode="json")) for item in written])
            return True


@dataclass(frozen=True, slots=True)
class TaskTrail:
    """One task's view of the writer, which the search tool reports to
    (`research_tools.SearchObserver`): every step it writes is the task's round and
    sub-question's."""

    writer: TrailWriter
    round_number: int
    sub_question: int

    async def searching(self, queries: Sequence[str]) -> None:
        await self.writer.searching(self.round_number, self.sub_question, queries)

    async def read(self, passages: Sequence[Passage]) -> None:
        await self.writer.sources(self.round_number, self.sub_question, passages)


__all__ = [
    "DELIVERED_FRAGMENT_CHARACTERS",
    "PUBLISH_ATTEMPTS",
    "DeepResearchTrailResponse",
    "Known",
    "NoteStep",
    "PlanStep",
    "SearchingStep",
    "SourceStep",
    "StepLog",
    "SubQuestionState",
    "TaskTrail",
    "TrailItem",
    "TrailKind",
    "TrailSubQuestion",
    "TrailWriter",
    "WritingStep",
    "describe",
    "fragments",
    "known",
    "last_position",
    "rewind",
    "snapshot",
    "stream_delivered",
]
