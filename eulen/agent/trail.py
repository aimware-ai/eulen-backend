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

`seq` gives every step a position, one higher than the last, in the order the steps are published
— a run has one executor at a time, and each step is written and published under one lock — so
a client can merge a snapshot with the stream by position alone. Tasks run at once, so their steps
interleave in time; each carries `sub_question_id`, the sub-question it served, for a client to
group by. A run's trail is bounded by its own allowances: one plan step a round at most
(`deep_research_batch_ceiling` rounds), one search step per search (`deep_research_query_budget`),
one source step per document read (at most `deep_research_search_result_budget`, which counts
passages), one note per task (at most `findings.TASKS_PER_ROUND` a round) and one writing step —
`4 * ceiling + queries + results + 1` in all, 63 at the defaults. Work a resumed run redoes
replaces its steps rather than adding to them (below), so the read returns the trail whole.

## When a run resumes

A round is only checkpointed when it ends, so a run resumed after a crash or a lost lease redoes
the round it was in. Its steps would otherwise appear twice, so the checkpoint records the last
position its state covers (`RunCheckpoint.trail_seq`), and the resuming claim deletes every step
after it in the claim's own transaction and publishes `EventKind.RESEARCH_TRAIL_RESET`, which
tells a live client to drop the same steps. Positions are never reused (`DeepResearchRun.
trail_seq`), so the reset, the steps it drops and the steps that replace them stay in one order.

**A step that cannot be written is not the run's failure.** The trail is the student's view of the
work, not the work: a write that fails is logged and the research goes on, exactly as a progress
event that cannot be published is. A lost lease is the exception — it is the run's to stop on.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.agent import runs
from eulen.agent.checkpoint import RunCheckpoint
from eulen.agent.models import DeepResearchRun, DeepResearchStatus, DeepResearchTrailItem
from eulen.chat.streaming import Event, GenerationStream, research_trail, research_trail_reset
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
    """The step's position in the run's trail: unique, and one higher than any step or reset
    before it (gaps are positions a resumed run dropped)."""

    round: int
    """The research round the step belongs to, from 1. A plan's is the round it plans; the
    writing step's is how many rounds the run finished, which is 0 for a run whose student's
    budget could not hold a first one."""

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
    work established — or null where the task kept no finding a source supports (or could not
    finish), so a claim nothing supports is never shown; `state` says what the client should."""

    state: SubQuestionState | None
    """Where the sub-question stands now, or null for a task that took the question as a whole."""


class WritingStep(_Step):
    kind: Literal["writing"] = "writing"


TrailItem = Annotated[
    PlanStep | SearchingStep | SourceStep | NoteStep | WritingStep, Field(discriminator="kind")
]
_ITEM: Final[TypeAdapter[TrailItem]] = TypeAdapter(TrailItem)


class DeepResearchTrailResponse(BaseModel):
    """`GET /v1/deep-research/{id}/trail`: the run's trail so far, in order, and where it stands.

    To follow it live from here, read `GET /v1/deep-research/{id}/stream` from its beginning
    (without `Last-Event-ID`) and ignore every `research_trail` and `research_trail_reset` event
    whose `seq` is at most `last_seq`: those are in `items`, or were dropped before it was read.
    Everything after it arrives in order, with no gap and nothing twice."""

    model_config = ConfigDict(frozen=True)

    run_id: uuid.UUID
    status: DeepResearchStatus
    items: tuple[TrailItem, ...]
    last_seq: int
    """The highest position this read accounts for."""


_KINDS: Final = frozenset(kind.value for kind in TrailKind)


def describe(row: DeepResearchTrailItem) -> TrailItem | None:
    """A stored step as a client is given it, or `None` for a kind this release does not know."""
    if row.kind not in _KINDS:
        return None
    return _ITEM.validate_python(
        {
            **row.data,
            "id": row.id,
            "seq": row.seq,
            "round": row.round,
            "kind": row.kind,
            "sub_question_id": _sub_question_id(row.sub_question),
        }
    )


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
        last_seq=max([issued, *(row.seq for row in stored)]),
    )


async def rewind(session: AsyncSession, run: DeepResearchRun, covered: int) -> Event | None:
    """Drop the steps after `covered`, the last position the run's checkpoint accounts for, and
    return the reset that tells a live client to drop them too — or `None` where there are none.

    In the resuming claim's transaction, under its row lock (`deep_research._claim`): the work
    those steps described is about to be redone, and would otherwise be shown twice."""
    if run.trail_seq <= covered:
        return None
    await session.execute(
        delete(DeepResearchTrailItem).where(
            DeepResearchTrailItem.run_id == run.id, DeepResearchTrailItem.seq > covered
        )
    )
    run.trail_seq += 1
    return research_trail_reset(seq=run.trail_seq, after_seq=covered)


async def documents_read(session: AsyncSession, run_id: uuid.UUID) -> set[uuid.UUID]:
    """The documents the run's trail has already named, so a resumed run names none again."""
    rows = await session.execute(
        select(DeepResearchTrailItem.document_id).where(
            DeepResearchTrailItem.run_id == run_id,
            DeepResearchTrailItem.document_id.is_not(None),
        )
    )
    return {document for document in rows.scalars().all() if document is not None}


Lock = Callable[[AsyncSession], Awaitable[DeepResearchRun]]
"""The run, row-locked and proved still this executor's (`deep_research._Execution._lock`)."""


class TrailWriter:
    """One executor's writer of its run's trail: each step a short transaction fenced by the
    lease, then published, one at a time so positions and the stream agree."""

    def __init__(
        self,
        *,
        database: Database,
        stream: GenerationStream,
        run_id: uuid.UUID,
        lock: Lock,
        checkpoint: RunCheckpoint,
        documents: set[uuid.UUID],
    ) -> None:
        self._database = database
        self._stream = stream
        self._run_id = run_id
        self._lock = lock
        self._checkpoint = checkpoint
        self._documents = documents
        self._order = asyncio.Lock()

    async def publish(self, event: Event) -> None:
        """Publish an event the trail's order depends on — a reset — after the commit that
        decided it. A courtesy like every stream event: the rows already say the same."""
        try:
            await self._stream.publish(str(self._run_id), event)
        except Exception:
            logger.warning(
                "A run's trail could not be published; its rows say it",
                exc_info=True,
                extra={"deep_research_run_id": str(self._run_id)},
            )

    async def plan(self, round_number: int, sub_questions: Sequence[tuple[int, str]]) -> None:
        if not sub_questions:
            return
        await self._add(
            TrailKind.PLAN,
            round_number,
            None,
            {
                "sub_questions": [
                    {"id": _sub_question_id(number), "text": text} for number, text in sub_questions
                ]
            },
        )

    async def searching(self, round_number: int, sub_question: int, query: str) -> None:
        await self._add(
            TrailKind.SEARCHING, round_number, sub_question, {"query": " ".join(query.split())}
        )

    async def sources(
        self, round_number: int, sub_question: int, passages: Sequence[Passage]
    ) -> None:
        for passage in passages:
            await self._add(
                TrailKind.SOURCE,
                round_number,
                sub_question,
                {"title": passage.document_title},
                document_id=passage.document_id,
            )

    async def note(
        self,
        round_number: int,
        sub_question: int,
        text: str | None,
        state: SubQuestionState | None,
    ) -> None:
        await self._add(
            TrailKind.NOTE,
            round_number,
            sub_question,
            {"text": text, "state": state.value if state is not None else None},
        )

    async def writing(self, round_number: int) -> None:
        await self._add(TrailKind.WRITING, round_number, None, {})

    def for_task(self, round_number: int, sub_question: int) -> TaskTrail:
        return TaskTrail(self, round_number, sub_question)

    async def _add(
        self,
        kind: TrailKind,
        round_number: int,
        sub_question: int | None,
        data: dict[str, Any],
        *,
        document_id: uuid.UUID | None = None,
    ) -> None:
        async with self._order:
            if document_id is not None and document_id in self._documents:
                return
            try:
                async with self._database.session() as session:
                    run = await self._lock(session)
                    run.trail_seq += 1
                    row = DeepResearchTrailItem(
                        run_id=self._run_id,
                        seq=run.trail_seq,
                        round=round_number,
                        kind=kind.value,
                        sub_question=sub_question or None,
                        document_id=document_id,
                        data=data,
                    )
                    session.add(row)
                    await session.flush()
                    item = describe(row)
            except runs.LeaseLostError:
                raise
            except Exception:
                logger.warning(
                    "A step of a run's trail could not be written; the run goes on",
                    exc_info=True,
                    extra={"deep_research_run_id": str(self._run_id), "trail_kind": kind.value},
                )
                return
            assert item is not None
            self._checkpoint.trail_seq = item.seq
            if document_id is not None:
                self._documents.add(document_id)
            await self.publish(research_trail(item.model_dump(mode="json")))


@dataclass(frozen=True, slots=True)
class TaskTrail:
    """One task's view of the writer, which the search tool reports to
    (`research_tools.SearchObserver`): every step it writes is the task's round and
    sub-question's."""

    writer: TrailWriter
    round_number: int
    sub_question: int

    async def searching(self, query: str) -> None:
        await self.writer.searching(self.round_number, self.sub_question, query)

    async def read(self, passages: Sequence[Passage]) -> None:
        await self.writer.sources(self.round_number, self.sub_question, passages)


__all__ = [
    "DeepResearchTrailResponse",
    "NoteStep",
    "PlanStep",
    "SearchingStep",
    "SourceStep",
    "SubQuestionState",
    "TaskTrail",
    "TrailItem",
    "TrailKind",
    "TrailSubQuestion",
    "TrailWriter",
    "WritingStep",
    "describe",
    "documents_read",
    "rewind",
    "snapshot",
]
