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
from collections.abc import Collection
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.agent.deep_research import skills_of
from eulen.agent.models import (
    CouncilSession,
    CouncilStage,
    CouncilStatus,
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
    ReportKind,
    ReportSource,
    TaskDeadline,
    TaskResult,
)
from eulen.chat.models import Message, Thread
from eulen.chat.schemas import CouncilSessionSummary, DeepResearchResponse
from eulen.chat.service import in_app

__all__ = ["AgentQueries", "describe_run", "shown_run", "shown_session"]

_WORKING = (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING)
_DELIBERATING = (CouncilStatus.QUEUED, CouncilStatus.RUNNING)


async def shown_run(
    session: AsyncSession, run_id: uuid.UUID, user_id: uuid.UUID
) -> DeepResearchRun:
    """The account's own run, or `not_found`: what every route of the app about one run reads.

    One asked for with an Eulen Kit key is not shown there (§16.7), as its thread is not."""
    run = await session.scalar(
        select(DeepResearchRun)
        .join(Thread, Thread.id == DeepResearchRun.thread_id)
        .where(DeepResearchRun.id == run_id, DeepResearchRun.user_id == user_id, in_app())
    )
    if run is None:
        raise errors.not_found()
    return run


async def shown_session(
    session: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID
) -> CouncilSession:
    """`shown_run`, for a Council session. One that names no thread yet is the app's."""
    found = await session.scalar(
        select(CouncilSession)
        .outerjoin(Thread, Thread.id == CouncilSession.thread_id)
        .where(CouncilSession.id == session_id, CouncilSession.user_id == user_id, in_app())
    )
    if found is None:
        raise errors.not_found()
    return found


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
        created_at=run.created_at,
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

        Active and completed tasks, and only those with a deadline in the future. A one-off
        preparation completes when it runs, which is its lead ahead of the deadline (`_advance`):
        the work is done and the exam is still to come, so it stays until its deadline passes. A
        paused task's deadline is not upcoming — §14.5 makes a paused task one that will not
        run — a cancelled one was ended by the student, and a deadline that has passed is history
        rather than a thing to prepare for.
        """
        rows = await session.execute(
            select(ScheduledTask)
            .where(ScheduledTask.user_id == user_id)
            .where(ScheduledTask.status.in_((TaskStatus.ACTIVE, TaskStatus.COMPLETED)))
            .where(ScheduledTask.deadline_at.is_not(None))
            .where(ScheduledTask.deadline_at >= now)
            .order_by(ScheduledTask.deadline_at)
            .limit(limit)
        )
        return tuple(
            TaskDeadline(
                task_id=task.id,
                instruction=task.instruction,
                due_at=deadline,
                course_id=task.course_id,
            )
            for task in rows.scalars().all()
            if (deadline := task.deadline_at) is not None
        )

    async def last_scheduled_by_course(
        self, session: AsyncSession, *, user_id: uuid.UUID
    ) -> dict[uuid.UUID, datetime]:
        """The student's own tasks about a course, by the later of when each was made and when
        its schedule was last changed (`rescheduled_at`). A paused or finished one still counts,
        since they set it; one they cancelled is work they took back."""
        rows = await session.execute(
            select(
                ScheduledTask.course_id,
                func.max(func.coalesce(ScheduledTask.rescheduled_at, ScheduledTask.created_at)),
            )
            .where(
                ScheduledTask.user_id == user_id,
                ScheduledTask.course_id.is_not(None),
                ScheduledTask.status != TaskStatus.CANCELLED,
            )
            .group_by(ScheduledTask.course_id)
        )
        return {course_id: at for course_id, at in rows.tuples().all() if course_id is not None}

    async def monitored_results(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        since: datetime,
        limit: int,
    ) -> tuple[TaskResult, ...]:
        """Recent task runs that surfaced something, of every task kind (§17.1; founder
        decision D18, 2026-12-10): filtered on `surfaced`, never on the task's kind."""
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
        """What this student's tasks actually surfaced, of every task kind (§17.3; D18).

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
        another student owns is answered exactly as an id that names nothing. So is one an Eulen
        Kit key asked for: the app shows nothing of those (§16.7). The join is an outer one for
        the sessions that have no thread (`CouncilSession.thread_id`).
        """
        council = await session.scalar(
            select(CouncilSession)
            .outerjoin(Thread, Thread.id == CouncilSession.thread_id)
            .where(
                CouncilSession.id == subject_id,
                CouncilSession.user_id == owner_id,
                in_app(),
            )
        )
        if council is None:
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

    async def reports(
        self, session: AsyncSession, *, origins: Collection[uuid.UUID]
    ) -> dict[uuid.UUID, ReportSource]:
        """Which of `origins` are reports (§16.4): three queries, however many are asked about.

        The run is found by the message it wrote, not by the message being read or exported:
        §7.3's copy of a report must still recognise the report it copies — which is why the
        caller asks with `chat.service.origin`. A task's result is named by its run's
        `result_ref`, which holds the posted message's id as text. A Deep Research report is
        recognised first, as the export always recognised it, then a Council answer; each carries
        its run or session and that one's student, so a thread's read can name it, and its
        question, to the one reader who may follow its trail (`MessageResponse.research_run_id`,
        `research_query`, `council_session_id`, `council_question`). Where two rows name one
        message — which nothing writes — the oldest decides, so the answer never depends on scan
        order. `ix_deep_research_runs_message_id`, `ix_council_sessions_message_id` and
        `ix_task_runs_result_ref` answer them.
        """
        wanted = set(origins)
        if not wanted:
            return {}
        found: dict[uuid.UUID, ReportSource] = {}
        research = await session.execute(
            select(
                DeepResearchRun.message_id,
                DeepResearchRun.query,
                DeepResearchRun.id,
                DeepResearchRun.user_id,
            )
            .where(DeepResearchRun.message_id.in_(wanted))
            .order_by(DeepResearchRun.created_at, DeepResearchRun.id)
        )
        for message_id, question, run_id, run_user_id in research.all():
            if message_id is not None:
                found.setdefault(
                    message_id,
                    ReportSource(
                        ReportKind.DEEP_RESEARCH,
                        question,
                        run_id=run_id,
                        run_user_id=run_user_id,
                    ),
                )
        deliberated = await session.execute(
            select(
                CouncilSession.message_id,
                CouncilSession.question,
                CouncilSession.id,
                CouncilSession.user_id,
            )
            .where(CouncilSession.message_id.in_(wanted - found.keys()))
            .order_by(CouncilSession.created_at, CouncilSession.id)
        )
        for message_id, question, session_id, session_user_id in deliberated.all():
            if message_id is not None:
                found.setdefault(
                    message_id,
                    ReportSource(
                        ReportKind.COUNCIL,
                        question,
                        run_id=session_id,
                        run_user_id=session_user_id,
                    ),
                )
        remaining = {str(origin): origin for origin in wanted - found.keys()}
        if not remaining:
            return found
        tasks = await session.execute(
            select(TaskRun.result_ref, ScheduledTask.instruction)
            .join(ScheduledTask, ScheduledTask.id == TaskRun.task_id)
            .where(TaskRun.result_ref.in_(remaining))
            .order_by(TaskRun.created_at, TaskRun.id)
        )
        for result_ref, instruction in tasks.all():
            if result_ref is not None:
                found.setdefault(
                    remaining[result_ref], ReportSource(ReportKind.TASK_RESULT, instruction)
                )
        return found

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

    async def open_council_sessions(
        self, session: AsyncSession, *, thread_id: uuid.UUID
    ) -> tuple[CouncilSessionSummary, ...]:
        """The thread's sessions still `queued` or `running`, oldest first (§13.2), by the thread
        alone, for `open_research_runs`' reason. `ix_council_sessions_thread_id_status` answers
        it."""
        rows = await session.execute(
            select(CouncilSession)
            .where(CouncilSession.thread_id == thread_id, CouncilSession.status.in_(_DELIBERATING))
            .order_by(CouncilSession.created_at, CouncilSession.id)
        )
        return tuple(
            CouncilSessionSummary(
                id=row.id,
                thread_id=thread_id,
                user_id=row.user_id,
                status=row.status,
                created_at=row.created_at,
                cancel_requested=row.cancel_requested_at is not None,
            )
            for row in rows.scalars().all()
        )
