"""`AgentReads` over `agent`'s own tables (B6).

**The interface is declared beneath `chat` (`eulen/chat/agent_reads.py`) and implemented
here.** The blocks that display agent work — the Dashboard, the recap and the export
writer — sit in or beside `agent`'s own layer and may not import it. The contract they call
lives below them, and the composition root registers this implementation into it
(`register_agent_reads`): `agent` importing that contract is a downward import, which is why
the vocabulary is shared and the queries stay here.

**These are the queries those callers used to write.** Each moved out of the module that
needed the answer (`retention/dashboard.py`, `retention/recap.py`,
`workspace/exports.py`) with its predicates, ordering and limit intact. What stayed behind
is the shaping each caller owns — a card's label, a report's title, an export's refusal —
which is why the instructions here are returned raw and `retention.recap.label` is applied
where the card is built.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.agent.deep_research import skills_of
from eulen.agent.models import (
    CouncilSession,
    CouncilStage,
    CouncilTake,
    DeepResearchRun,
    DeepResearchStatus,
    ScheduledTask,
    StudyGroupMember,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.chat.agent_reads import (
    AgentReads,
    CouncilDeliberation,
    TaskDeadline,
    TaskResult,
)
from eulen.chat.models import Message
from eulen.chat.schemas import DeepResearchResponse

__all__ = ["AgentQueries", "describe_run"]

_WORKING = (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING)


async def describe_run(session: AsyncSession, run: DeepResearchRun) -> DeepResearchResponse:
    """A run as a client sees it (§12.3): `GET /v1/deep-research/{id}` and a thread's read.

    `thread_id` is where the report is, which is where the run was asked for unless its student
    has since lost access to that thread — then it is their own copy (§16.5.1).
    """
    delivered = await session.get(Message, run.message_id) if run.message_id else None
    return DeepResearchResponse(
        id=run.id,
        thread_id=delivered.thread_id if delivered is not None else run.thread_id,
        user_id=run.user_id,
        status=run.status,
        query=run.query,
        batches_completed=run.batches_completed,
        confidence=run.confidence,
        stop_reason=run.stop_reason,
        message_id=run.message_id,
        started_at=run.started_at,
        finished_at=run.finished_at,
        skills=skills_of(run),
        cancel_requested=run.cancel_requested_at is not None and run.status in _WORKING,
    )


class AgentQueries(AgentReads):
    """`AgentReads` over the caller's session. Stateless: every query runs in the
    transaction the caller already owns, so an answer is read from the snapshot it is
    being rendered beside."""

    async def shared_group_ids(
        self, session: AsyncSession, *, user_id: uuid.UUID
    ) -> tuple[uuid.UUID, ...]:
        """The study groups this student is a member of (§16.5.1).

        The membership row is the whole answer: the table carries no status column
        (§32.58) — whether a member may act is computed at the point of use — so a
        membership that exists is a membership.
        """
        rows = await session.execute(
            select(StudyGroupMember.group_id).where(StudyGroupMember.user_id == user_id)
        )
        return tuple(rows.scalars().all())

    async def upcoming_deadlines(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        now: datetime,
        limit: int,
    ) -> tuple[TaskDeadline, ...]:
        """Deadline-driven tasks still ahead (§14.1, §17.1).

        Active tasks only, and only those with a deadline in the future. A paused task's
        deadline is not upcoming — §14.5 makes a paused task one that will not run — and a
        deadline that has passed is history rather than a thing to prepare for.
        """
        rows = await session.execute(
            select(ScheduledTask)
            .where(ScheduledTask.user_id == user_id)
            .where(ScheduledTask.status == TaskStatus.ACTIVE)
            .where(ScheduledTask.deadline_at.is_not(None))
            .where(ScheduledTask.deadline_at >= now)
            .order_by(ScheduledTask.deadline_at)
            .limit(limit)
        )
        return tuple(
            TaskDeadline(task_id=task.id, instruction=task.instruction, due_at=deadline)
            for task in rows.scalars().all()
            if (deadline := task.deadline_at) is not None
        )

    async def monitored_results(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        since: datetime,
        limit: int,
    ) -> tuple[TaskResult, ...]:
        """Recent recurring-monitoring runs that surfaced something (§14.3, §17.1)."""
        rows = await session.execute(
            select(ScheduledTask, TaskRun)
            .join(TaskRun, TaskRun.task_id == ScheduledTask.id)
            .where(ScheduledTask.user_id == user_id)
            .where(TaskRun.status == TaskRunStatus.SUCCEEDED)
            .where(TaskRun.surfaced.is_(True))
            .where(TaskRun.finished_at >= since)
            .order_by(TaskRun.finished_at.desc())
            .limit(limit)
        )
        return tuple(
            TaskResult(
                task_id=task.id,
                instruction=task.instruction,
                finished_at=finished,
                result_ref=run.result_ref,
            )
            for task, run in rows.all()
            if (finished := run.finished_at) is not None
        )

    async def surfaced_instructions(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        since: datetime,
        until: datetime,
        limit: int,
    ) -> tuple[str, ...]:
        """What this student's monitoring tasks actually surfaced (§17.3, §14.3).

        Named by the task's own instruction: a `scheduled_tasks` row carries an
        instruction rather than a title (§14.2), and the student's own words for what they
        asked Eulen to watch are the most recognisable label available. Grouped by task,
        so a task that surfaced three times in the window is one line.
        """
        rows = await session.execute(
            select(ScheduledTask.instruction)
            .join(TaskRun, TaskRun.task_id == ScheduledTask.id)
            .where(ScheduledTask.user_id == user_id)
            .where(TaskRun.status == TaskRunStatus.SUCCEEDED)
            .where(TaskRun.surfaced.is_(True))
            .where(TaskRun.finished_at >= since)
            .where(TaskRun.finished_at < until)
            .group_by(ScheduledTask.id, ScheduledTask.instruction)
            .order_by(ScheduledTask.instruction)
            .limit(limit)
        )
        return tuple(rows.scalars().all())

    async def council_deliberation(
        self,
        session: AsyncSession,
        *,
        subject_id: uuid.UUID,
        owner_id: uuid.UUID,
    ) -> CouncilDeliberation | None:
        """A deliberation is exported as its synthesis only (§16.4).

        Every subject is the requester's own or it does not exist (§21.2), so a session
        another student owns is answered exactly as an id that names nothing.
        """
        council = await session.get(CouncilSession, subject_id)
        if council is None or council.user_id != owner_id:
            return None
        synthesis = (
            await session.execute(
                select(CouncilTake.content).where(
                    CouncilTake.session_id == subject_id,
                    CouncilTake.stage == CouncilStage.SYNTHESIS,
                )
            )
        ).scalar_one_or_none()
        return CouncilDeliberation(question=council.question, synthesis=synthesis)

    async def deep_research_question(
        self, session: AsyncSession, *, origin: uuid.UUID
    ) -> str | None:
        """The question a Deep Research run asked, where `origin` names its answer.

        The run is found by the message the run wrote, not by the message being exported:
        §7.3's copy of a report must still recognise the report it copies.
        """
        return (
            await session.execute(
                select(DeepResearchRun.query).where(DeepResearchRun.message_id == origin).limit(1)
            )
        ).scalar_one_or_none()

    async def open_research_runs(
        self, session: AsyncSession, *, thread_id: uuid.UUID
    ) -> tuple[DeepResearchResponse, ...]:
        """The thread's runs still `queued` or `running`, oldest first (§7.1, §12.3).

        By the thread alone, whoever started each run: the caller has decided the reader may
        read the thread, and every participant already sees these runs' progress on its
        activity stream (§16.5). `ix_deep_research_runs_thread_id_status` answers it.
        """
        rows = await session.execute(
            select(DeepResearchRun)
            .where(DeepResearchRun.thread_id == thread_id, DeepResearchRun.status.in_(_WORKING))
            .order_by(DeepResearchRun.created_at, DeepResearchRun.id)
        )
        return tuple([await describe_run(session, run) for run in rows.scalars().all()])

    async def task_instruction_for_result(
        self, session: AsyncSession, *, result_ref: str
    ) -> str | None:
        """The instruction of the task whose run produced `result_ref`, where one did."""
        return (
            await session.execute(
                select(ScheduledTask.instruction)
                .join(TaskRun, TaskRun.task_id == ScheduledTask.id)
                .where(TaskRun.result_ref == result_ref)
                .limit(1)
            )
        ).scalar_one_or_none()
