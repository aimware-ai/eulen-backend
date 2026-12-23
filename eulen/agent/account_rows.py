"""`agent`'s share of §25.4's account export (D6(a), `EULEN_MODULAR_MONOLITH.md` §4.3 B6).

`analytics.account_export` assembles one account's complete record, and `analytics` sits beside
`agent` in the layer contract, so it may not read `agent`'s tables. This is what `agent` hands it
instead: every table it owns that names an account, each with the one query that scopes it to the
subject — in the `AccountRows` shape the export declares, which this class satisfies structurally
and the worker hands to the export. The queries are the export's own, moved here verbatim; where
each lands in the archive, and how its rows are serialised and redacted, stays the export's.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Select, or_, select

from eulen.agent.models import (
    CouncilSession,
    CouncilTake,
    CouncilTrailItem,
    DeepResearchRun,
    DeepResearchTrailItem,
    ScheduledTask,
    StudyGroup,
    StudyGroupCardSet,
    StudyGroupEvent,
    StudyGroupInvite,
    StudyGroupMember,
    StudyGroupReport,
    TaskRun,
)


class AgentAccountRows:
    """`analytics.account_export.AccountRows`, as `agent` fills it."""

    def tables(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        subject_tasks = (
            select(ScheduledTask.id)
            .where(ScheduledTask.user_id == subject_user_id)
            .scalar_subquery()
        )
        subject_runs = (
            select(DeepResearchRun.id)
            .where(DeepResearchRun.user_id == subject_user_id)
            .scalar_subquery()
        )
        subject_sessions = (
            select(CouncilSession.id)
            .where(CouncilSession.user_id == subject_user_id)
            .scalar_subquery()
        )
        # A group the account owns, is in, or ever was in — a departed member's row is gone, and
        # what remains of their time there is the history (`StudyGroupEvent`). Only the subject's
        # own rows of each group table: other members' words and memberships are theirs, and stay
        # out.
        took_part = or_(
            StudyGroupEvent.actor_user_id == subject_user_id,
            StudyGroupEvent.subject_user_id == subject_user_id,
        )
        return {
            "scheduled_tasks": select(ScheduledTask).where(
                ScheduledTask.user_id == subject_user_id
            ),
            "task_runs": select(TaskRun).where(TaskRun.task_id.in_(subject_tasks)),
            "deep_research_runs": select(DeepResearchRun).where(
                DeepResearchRun.user_id == subject_user_id
            ),
            "deep_research_trail_items": select(DeepResearchTrailItem)
            .where(DeepResearchTrailItem.run_id.in_(subject_runs))
            .order_by(DeepResearchTrailItem.run_id, DeepResearchTrailItem.seq),
            "council_sessions": select(CouncilSession).where(
                CouncilSession.user_id == subject_user_id
            ),
            "council_takes": select(CouncilTake).where(
                CouncilTake.session_id.in_(subject_sessions)
            ),
            "council_trail_items": select(CouncilTrailItem)
            .where(CouncilTrailItem.session_id.in_(subject_sessions))
            .order_by(CouncilTrailItem.session_id, CouncilTrailItem.seq),
            "study_groups": select(StudyGroup)
            .where(
                or_(
                    StudyGroup.owner_user_id == subject_user_id,
                    StudyGroup.id.in_(
                        select(StudyGroupMember.group_id).where(
                            StudyGroupMember.user_id == subject_user_id
                        )
                    ),
                    StudyGroup.id.in_(select(StudyGroupEvent.group_id).where(took_part)),
                )
            )
            .order_by(StudyGroup.created_at),
            "study_group_members": select(StudyGroupMember)
            .where(StudyGroupMember.user_id == subject_user_id)
            .order_by(StudyGroupMember.created_at),
            "study_group_invites": select(StudyGroupInvite)
            .where(
                or_(
                    StudyGroupInvite.created_by == subject_user_id,
                    StudyGroupInvite.redeemed_by == subject_user_id,
                )
            )
            .order_by(StudyGroupInvite.created_at),
            "study_group_reports": select(StudyGroupReport)
            .where(
                or_(
                    StudyGroupReport.reporter_user_id == subject_user_id,
                    StudyGroupReport.reported_user_id == subject_user_id,
                )
            )
            .order_by(StudyGroupReport.created_at),
            "study_group_card_sets": select(StudyGroupCardSet)
            .where(StudyGroupCardSet.shared_by == subject_user_id)
            .order_by(StudyGroupCardSet.created_at),
            "study_group_events": select(StudyGroupEvent)
            .where(took_part)
            .order_by(StudyGroupEvent.created_at),
        }

    def storage_keys(self, subject_user_id: uuid.UUID) -> dict[str, Select[Any]]:
        """`agent` stores no object an account's record references."""
        return {}


__all__ = ["AgentAccountRows"]
