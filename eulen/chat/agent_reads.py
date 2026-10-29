"""The agent's read side, as the blocks that show its work reach it (B6).

**The contract sits here; the implementation sits in `agent`.** `agent | workspace |
retention | billing | analytics` are one layer, so none of them may import another, and
`chat` sits beneath them, so it may not import one either. A Dashboard widget, a recap
line, an export title and a chat turn's skill catalogue all read `agent`'s rows, and every
one of those is a direction the layer contract forbids. This module is the vocabulary those
reads are asked in — a `Protocol`, the records it answers with, and the error a refused
invocation raises — and it deliberately imports nothing from `eulen.agent`.

**The implementation is registered, not imported.** `register_agent_reads` is called once
where the application is assembled: `eulen/main.py`'s lifespan for the API process and
`eulen/worker.py`'s `on_startup` for the worker, which are the two roles that serve these
reads. `eulen/scheduler.py` displays nothing and registers nothing. The shape is the one
`analytics.streams`, `accounts.service`'s departure hook and `data`'s dependency registry
already use.

**Every method takes the caller's session.** These are queries, not a second data layer:
the caller is already inside a transaction it owns — the Dashboard's read, the weekly
recap job, the export render — and a port that opened its own would answer from a
different snapshot than the rows it is rendering beside.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.subscriptions import Subscription
from eulen.inference.wire import Message

__all__ = [
    "AgentReads",
    "CouncilDeliberation",
    "SkillNotInvocableError",
    "SkillSuggestion",
    "TaskDeadline",
    "TaskResult",
    "agent_reads",
    "register_agent_reads",
]


class SkillNotInvocableError(ValueError):
    """A skill id was given that does not exist, is dormant, or is not this
    student's to invoke (§15.2, §15.5).

    One error for all three, following §21.2's "a prober learns nothing from which
    one they got": a skill another student owns and a skill that has gone dormant on
    downgrade look identical from outside.

    **Defined at the boundary rather than in `agent.skills`** (B6): this is what crosses
    it — a chat turn refuses an un-invokable skill before it streams, and it may only
    catch an error it can name without importing the layer above it. `agent.skills` raises
    and re-exports this same class, so there is one error and no translation.
    """


@dataclass(frozen=True, slots=True)
class SkillSuggestion:
    """One listed community skill this student has not adopted (§15.4, §17.1)."""

    skill_id: uuid.UUID
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class TaskDeadline:
    """One scheduled task with a deadline still ahead of it (§14.1, §17.1)."""

    task_id: uuid.UUID
    instruction: str
    due_at: datetime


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


class AgentReads(Protocol):
    """The reads other blocks ask `agent` for, implemented by `agent.queries`.

    Each method answers one caller's question over `agent`'s own tables. Nothing here
    shapes a card, a line or a document: the Dashboard labels a task with
    `retention.recap.label`, the export decides what it may export, and what these return
    is only the facts both are made of.
    """

    async def catalog(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        subscription: Subscription,
        max_entries: int,
        personal: bool,
        description_limit: int,
    ) -> Message | None:
        """A turn's region-A skill catalogue, or `None` for a student with no skills
        (§15.3). `personal=False` withholds this student's own skills in a shared thread."""

    async def invoke_skill(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        skill_id: uuid.UUID,
        subscription: Subscription,
        shared: bool,
    ) -> str:
        """The one skill body a student explicitly invoked (§15.2).

        Raises `SkillNotInvocableError` where the skill is not theirs to invoke.
        """

    async def suggested_skill(
        self, session: AsyncSession, *, user_id: uuid.UUID
    ) -> SkillSuggestion | None:
        """The newest listed community skill this student has not adopted (§15.4)."""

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
        """Active tasks whose deadline is still ahead, soonest first (§14.1, §17.1)."""

    async def monitored_results(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        since: datetime,
        limit: int,
    ) -> tuple[TaskResult, ...]:
        """Recurring-monitoring runs that surfaced something since `since`, newest
        first (§14.3, §17.1)."""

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

    async def deep_research_question(
        self, session: AsyncSession, *, origin: uuid.UUID
    ) -> str | None:
        """The question a Deep Research run asked, where `origin` names its answer (§16.4)."""

    async def task_instruction_for_result(
        self, session: AsyncSession, *, result_ref: str
    ) -> str | None:
        """The instruction of the task whose run produced `result_ref`, where one did."""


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
