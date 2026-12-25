"""The agent's read side, as the blocks that show its work reach it (B6).

**The contract sits here; the implementation sits in `agent`.** `agent | workspace |
retention | billing | analytics` are one layer, so none of them may import another, and
`chat` sits beneath them, so it may not import one either. A Dashboard widget, a recap
line, an export title and a thread's read (the runs still working in it) all read `agent`'s
rows, and every one of those is a direction the layer contract forbids. This module is the
vocabulary those reads are asked in — a `Protocol`, the records it answers with and a Deep
Research run's status and stop reason — and it deliberately imports nothing from
`eulen.agent`. Skills are no longer among them: Eulen's library is code on the platform tier
(`services.skills`), which every block reaches downward (§32.112).

**The implementation is registered, not imported.** `register_agent_reads` is called once
where the application is assembled: `eulen/main.py`'s lifespan for the API process and
`eulen/worker.py`'s `on_startup` for the worker, which are the two roles that serve these
reads. `eulen/scheduler.py` displays nothing and registers nothing. The shape is the one
`accounts.events.streams`, `accounts.service`'s departure hook and `data`'s dependency registry
already use.

**Every method takes the caller's session.** These are queries, not a second data layer:
the caller is already inside a transaction it owns — the Dashboard's read, the weekly
recap job, the export render — and a port that opened its own would answer from a
different snapshot than the rows it is rendering beside.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from eulen.chat.schemas import CouncilSessionSummary, DeepResearchResponse

__all__ = [
    "AgentReads",
    "CouncilDeliberation",
    "CouncilStatus",
    "DeepResearchStatus",
    "DeepResearchStopReason",
    "ReportKind",
    "ReportSource",
    "TaskDeadline",
    "TaskResult",
    "agent_reads",
    "register_agent_reads",
]


# A Deep Research run's status and stop reason are declared here rather than beside
# `deep_research_runs` because a thread's read describes the runs still working in it (§7.1)
# and `chat` may not import `agent`; `agent.models` stores and exports them.


class DeepResearchStatus(StrEnum):
    """A run's lifecycle (§12.3). Durable, resumable, cancellable — one status column
    is the whole of what a client or a reattaching dispatcher needs to know."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class CouncilStatus(StrEnum):
    """A Council session's lifecycle (§13.2), declared here for `DeepResearchStatus`'s reason: a
    thread's read lists the sessions still working in it (`ThreadDetail.council_sessions`)."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class DeepResearchStopReason(StrEnum):
    """Why a run stopped (§12.3, §32.47). Recorded so a saturating query and a
    ceiling-bound one are distinguishable after the fact rather than both just "done"."""

    SATURATED = "saturated"
    """The confidence signal crossed the threshold — the ordinary, successful stop."""

    BATCH_CEILING = "batch_ceiling"
    CREDIT_CEILING = "credit_ceiling"
    SEARCH_CEILING = "search_ceiling"
    """The run's search allowance — its queries or its results — was spent. Distinct from
    `SATURATED`: a run that could not search any more has not shown that there is nothing
    more to find."""

    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class TaskDeadline:
    """One scheduled task with a deadline still ahead of it (§14.1, §17.1)."""

    task_id: uuid.UUID
    instruction: str
    due_at: datetime
    course_id: uuid.UUID | None = None
    """The catalogue course the task is filed under (`scheduled_tasks.course_id`, exam
    preparation for that course), or `None` for a task filed under none (§32.127)."""


@dataclass(frozen=True, slots=True)
class TaskResult:
    """One recurring-monitoring run that surfaced something (§14.3, §17.1).

    `result_ref` is `None` where the run produced no addressable result, which the run's
    own row already allows (`task_runs.result_ref`).
    """

    task_id: uuid.UUID
    instruction: str
    finished_at: datetime
    result_ref: str | None


@dataclass(frozen=True, slots=True)
class CouncilDeliberation:
    """A Council session's question and its synthesis, where one exists (§16.4).

    `synthesis` is `None` until the synthesis stage has produced a take — the export
    refuses that case with its own reason rather than assembling a document from the
    deliberation's partial work.
    """

    question: str
    synthesis: str | None


class ReportKind(StrEnum):
    """What makes a message an exportable report (§16.4) — `MessageResponse.report` on the wire.

    Declared here rather than in `agent` because a thread's read marks each message with it and
    `chat` may not import `agent`."""

    DEEP_RESEARCH = "deep_research"
    """A Deep Research run's write-up (§12.3)."""

    TASK_RESULT = "task_result"
    """An agent task's result, posted to a thread (§14)."""

    COUNCIL = "council"
    """A Council session's answer, delivered into the thread it was asked in (§13.2; founder,
    2026-12-15). Exported as the answer alone, as the deliberation's synthesis always was
    (§16.4)."""


@dataclass(frozen=True, slots=True)
class ReportSource:
    """Why a message is a report, and what it answered (§16.4).

    `title` is raw: the Deep Research or Council question, or the task's instruction as the
    student wrote it. The export shapes it (`services.labels.label` for a task); the thread read
    uses `kind`, and `run_id` and the question in `title` where its reader is `run_user_id`."""

    kind: ReportKind
    title: str
    run_id: uuid.UUID | None = None
    """The Deep Research run or Council session that wrote the report; `None` on a task's
    result."""

    run_user_id: uuid.UUID | None = None
    """That run's or session's student — the one reader its trail is shown to (§12.3, §13.2);
    `None` with `run_id`."""


class AgentReads(Protocol):
    """The reads other blocks ask `agent` for, implemented by `agent.queries`.

    Each method answers one caller's question over `agent`'s own tables. Nothing here
    shapes a card, a line or a document: the Dashboard labels a task with
    `retention.recap.label`, the export decides what it may export, and what these return
    is only the facts both are made of.
    """

    async def shared_group_ids(
        self, session: AsyncSession, *, user_id: uuid.UUID
    ) -> tuple[uuid.UUID, ...]:
        """The study groups this student is still a member of (§16.5.1).

        The Dashboard admits a shared thread the student has written in through these
        ids; the membership table is `agent`'s.
        """

    async def upcoming_deadlines(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        now: datetime,
        limit: int,
    ) -> tuple[TaskDeadline, ...]:
        """Tasks whose deadline is still ahead, soonest first (§14.1, §17.1): active ones, and
        those that have done their work before it."""

    async def last_scheduled_by_course(
        self, session: AsyncSession, *, user_id: uuid.UUID
    ) -> dict[uuid.UUID, datetime]:
        """When this student last set or rescheduled a task for each course they have one for
        (§32.134) — their own act, never a run of the task's. A cancelled task is left out."""

    async def monitored_results(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        since: datetime,
        limit: int,
    ) -> tuple[TaskResult, ...]:
        """Task runs of every kind that surfaced something since `since`, newest first
        (§17.1, D18)."""

    async def surfaced_instructions(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        since: datetime,
        until: datetime,
        limit: int,
    ) -> tuple[str, ...]:
        """The distinct task instructions whose runs surfaced in `[since, until)` (§17.3)."""

    async def council_deliberation(
        self,
        session: AsyncSession,
        *,
        subject_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> CouncilDeliberation | None:
        """A deliberation this student owns, or `None` where it is not theirs (§16.4)."""

    async def reports(
        self, session: AsyncSession, *, origins: Collection[uuid.UUID]
    ) -> dict[uuid.UUID, ReportSource]:
        """Which of these messages are reports, and what each one answered (§16.4).

        `origins` are message ids as `chat.service.origin` gives them — a copy's original — so
        a copied report is recognised as the report it copies. A message a Deep Research run
        wrote is a `deep_research` report titled with the run's question, naming the run and its
        student; one a Council session delivered is a `council` report titled and named the same
        way by the session; one a task's run posted (`task_runs.result_ref`) is a `task_result`
        titled with the task's raw instruction. A message more than one names is, in that order,
        the first. A message none names is absent. A bounded number of queries however many ids
        are asked about, because a thread's read asks about every message on its path."""

    async def open_research_runs(
        self, session: AsyncSession, *, thread_id: uuid.UUID
    ) -> tuple[DeepResearchResponse, ...]:
        """The thread's Deep Research runs that have not ended — `queued` or `running` —
        oldest first, each described exactly as `GET /v1/deep-research/{id}` describes it
        (§7.1, §12.3). Whose run it is does not narrow the answer: the caller has already
        decided the reader may read the thread."""

    async def open_council_sessions(
        self, session: AsyncSession, *, thread_id: uuid.UUID
    ) -> tuple[CouncilSessionSummary, ...]:
        """The thread's Council sessions that have not ended — `queued` or `running` — oldest
        first, whoever started them (§13.2), for `open_research_runs`' reason."""


_reads: AgentReads | None = None


def register_agent_reads(reads: AgentReads | None) -> None:
    """Make `reads` the process's agent query interface. `None` unregisters it.

    `agent` owns the rows these reads answer from, so it cannot be imported from this
    layer or from the blocks beside it; registered once, where the application is
    assembled (`eulen/main.py`'s lifespan and `eulen/worker.py`'s `on_startup`), for the
    same reason `register_streams` and `register_departure` exist.
    """
    global _reads
    _reads = reads


def agent_reads() -> AgentReads:
    """The process's agent query interface.

    **There is no unregistered fallback.** A Dashboard with no tasks, a recap with no
    results and an export that claims a deliberation has no synthesis are not degraded
    answers — they are wrong ones — so a process that reaches this without registering is
    a composition bug, and it says so and names where the registration belongs.
    """
    if _reads is None:
        raise RuntimeError(
            "The agent query interface is not registered: eulen/main.py's lifespan and "
            "eulen/worker.py's on_startup call register_agent_reads."
        )
    return _reads
