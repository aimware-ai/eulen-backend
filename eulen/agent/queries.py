"""`AgentReads` over `agent`'s own tables (B6).

**The interface is declared beneath `chat` (`eulen/chat/agent_reads.py`) and implemented
here.** The blocks that display agent work — the Dashboard, the recap, the export writer
and a chat turn's skill catalogue — sit in or beside `agent`'s own layer and may not
import it. The contract they call lives below them, and the composition root registers
this implementation into it (`register_agent_reads`): `agent` importing that contract is a
downward import, which is why the vocabulary is shared and the queries stay here.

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

from eulen.accounts.subscriptions import Subscription
from eulen.agent import skills
from eulen.agent.models import (
    CouncilSession,
    CouncilStage,
    CouncilTake,
    DeepResearchRun,
    ScheduledTask,
    Skill,
    SkillPublication,
    SkillPublicationStatus,
    StudyGroupMember,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.chat.agent_reads import (
    AgentReads,
    CouncilDeliberation,
    SkillSuggestion,
    TaskDeadline,
    TaskResult,
)
from eulen.inference.wire import Message

__all__ = ["AgentQueries"]


class AgentQueries(AgentReads):
    """`AgentReads` over the caller's session. Stateless: every query runs in the
    transaction the caller already owns, so an answer is read from the snapshot it is
    being rendered beside."""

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
        """A turn's region-A skill catalogue, or `None` where the student has none (§15.3).

        The selection, the region and the personal filtering are `agent.skills`'; this
        makes the two calls a turn made directly before B6, in the caller's session.
        """
        entries = await skills.catalog_for(
            session,
            user_id,
            subscription=subscription,
            max_entries=max_entries,
            personal=personal,
        )
        return skills.catalog_message(entries, description_limit=description_limit)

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

        Raises `SkillNotInvocableError` where the skill is not theirs to invoke; the check
        and the body are `agent.skills`'.
        """
        return await skills.resolve_invocation(
            session,
            user_id=user_id,
            skill_id=skill_id,
            subscription=subscription,
            shared=shared,
        )

    async def suggested_skill(
        self, session: AsyncSession, *, user_id: uuid.UUID
    ) -> SkillSuggestion | None:
        """The newest listed community skill this student has not already adopted (§15.4).

        `None` where the library is empty or the student has adopted everything in it — a
        "suggested skill" card with nothing to suggest is a card about nothing, and §17.1's
        never-fabricate line applies to a widget as much as to the dashboard as a whole.
        """
        adopted = (
            select(Skill.adopted_from_skill_id)
            .where(Skill.owner_user_id == user_id)
            .where(Skill.adopted_from_skill_id.is_not(None))
            .scalar_subquery()
        )
        found = await session.execute(
            select(Skill)
            .join(SkillPublication, SkillPublication.skill_id == Skill.id)
            .where(SkillPublication.status == SkillPublicationStatus.LISTED)
            .where(Skill.owner_user_id != user_id)
            .where(Skill.id.not_in(adopted))
            .order_by(Skill.created_at.desc())
            .limit(1)
        )
        skill = found.scalars().first()
        if skill is None:
            return None
        return SkillSuggestion(skill_id=skill.id, name=skill.name, description=skill.description)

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
