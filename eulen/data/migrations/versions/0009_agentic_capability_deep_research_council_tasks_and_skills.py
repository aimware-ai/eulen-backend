"""Agentic capability — Deep Research, Council, agent tasks, skills & study groups

Revision ID: 0009
Revises: 0008
Created: 2026-09-05

Phase 10's ten tables (§12–§16.5) plus the three columns the phases that use them could
not add themselves (§4.2's practice of adding a column with the phase that can populate
it): `users.council_reasoning_default` and `users.timezone` (§13.4, §14.2), and
`threads.shared_thread_id` (§16.5).

**One new metered action.** `credit_action` gains `agent_task` for the lightweight task
shapes that carry no dedicated weight of their own (`eulen/accounts/metering.py`).
`ADD VALUE` is expand-only and needs no backfill (§30.4), and — following migration
0007's own note — it is not *used* anywhere in this migration, because Postgres refuses
a new enum value inside the transaction that added it.

**`model_purpose` needs no change.** Every purpose Phase 10 uses —
`deep_research_plan`, `deep_research_synthesis`, `council_take`, `council_review`,
`council_synthesis`, `agent_task`, `skill_suggestion` — was already declared in full by
migration 0003, following §9.4's rule that the enum is stated once rather than grown
phase by phase.

**Expand-migrate-contract throughout** (§30.4): every new table is additive, every new
column on an existing table is nullable or carries a server default, and the one enum
extension is append-only. An older process ignores tables and columns it does not know
about; nothing here requires a backfill or a rewrite of live data.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# ------------------------------------------------------------------------- enums ---
#
# Declared explicitly and created with `checkfirst=False` before any table that uses
# them, following 0002-0008: an inline `sa.Enum(...)` emits `CREATE TYPE` on every use,
# which is invisible until the second column that needs the same type fails.

DEEP_RESEARCH_STATUS = postgresql.ENUM(
    "queued",
    "running",
    "completed",
    "cancelled",
    "failed",
    name="deep_research_status",
    create_type=False,
)
DEEP_RESEARCH_STOP_REASON = postgresql.ENUM(
    "saturated",
    "batch_ceiling",
    "credit_ceiling",
    "cancelled",
    "failed",
    name="deep_research_stop_reason",
    create_type=False,
)
COUNCIL_STATUS = postgresql.ENUM(
    "queued",
    "running",
    "completed",
    "cancelled",
    "failed",
    name="council_status",
    create_type=False,
)
COUNCIL_STAGE = postgresql.ENUM(
    "take",
    "review",
    "synthesis",
    name="council_stage",
    create_type=False,
)
TASK_KIND = postgresql.ENUM(
    "recurring_monitoring",
    "deadline_prep",
    "parallel_research",
    name="task_kind",
    create_type=False,
)
TASK_SCHEDULE_KIND = postgresql.ENUM(
    "recurring",
    "deadline",
    name="task_schedule_kind",
    create_type=False,
)
TASK_STATUS = postgresql.ENUM(
    "active",
    "paused",
    "completed",
    "cancelled",
    name="task_status",
    create_type=False,
)
TASK_RUN_STATUS = postgresql.ENUM(
    "running",
    "succeeded",
    "failed",
    "skipped",
    name="task_run_status",
    create_type=False,
)
SKILL_PROVENANCE = postgresql.ENUM(
    "platform",
    "agent_created",
    "user_created",
    name="skill_provenance",
    create_type=False,
)
SKILL_STATUS = postgresql.ENUM("active", "dormant", name="skill_status", create_type=False)
SKILL_PUBLICATION_STATUS = postgresql.ENUM(
    "pending",
    "listed",
    "rejected",
    name="skill_publication_status",
    create_type=False,
)
STUDY_GROUP_ROLE = postgresql.ENUM(
    "owner",
    "contributor",
    "reader",
    name="study_group_role",
    create_type=False,
)
STUDY_GROUP_INVITE_ROLE = postgresql.ENUM(
    "owner",
    "contributor",
    "reader",
    name="study_group_invite_role",
    create_type=False,
)
REASONING_TEMPERATURE = postgresql.ENUM(
    "low",
    "medium",
    "high",
    name="reasoning_temperature",
    create_type=False,
)
"""Migration 0004's type, reused rather than recreated (§13.4) — `council_reasoning_
default` holds the same three values as `reasoning_default` and shares its Postgres
type; the two columns vary independently, but what either can hold does not."""

_ALL_ENUMS: tuple[postgresql.ENUM, ...] = (
    DEEP_RESEARCH_STATUS,
    DEEP_RESEARCH_STOP_REASON,
    COUNCIL_STATUS,
    COUNCIL_STAGE,
    TASK_KIND,
    TASK_SCHEDULE_KIND,
    TASK_STATUS,
    TASK_RUN_STATUS,
    SKILL_PROVENANCE,
    SKILL_STATUS,
    SKILL_PUBLICATION_STATUS,
    STUDY_GROUP_ROLE,
    STUDY_GROUP_INVITE_ROLE,
)
"""Every type this migration creates. `REASONING_TEMPERATURE` is deliberately absent —
it already exists and this migration only references it."""


def upgrade() -> None:
    bind = op.get_bind()
    for enum in _ALL_ENUMS:
        enum.create(bind, checkfirst=False)

    # ---------------------------------------------------------------------- skills ---

    op.create_table(
        "skills",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("provenance", SKILL_PROVENANCE, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("status", SKILL_STATUS, nullable=False),
        sa.Column("adopted_from_skill_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_skills_owner_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["adopted_from_skill_id"],
            ["skills.id"],
            name="fk_skills_adopted_from_skill_id_skills",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_skills"),
    )
    op.create_index("ix_skills_owner_user_id", "skills", ["owner_user_id"])

    op.create_table(
        "skill_publications",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("skill_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", SKILL_PUBLICATION_STATUS, nullable=False),
        sa.Column("reviewer_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["skill_id"], ["skills.id"], name="fk_skill_publications_skill_id_skills"
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"], ["users.id"], name="fk_skill_publications_reviewer_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_skill_publications"),
    )
    op.create_index("ix_skill_publications_status", "skill_publications", ["status"])

    # ---------------------------------------------------------- agent tasks & runs ---

    op.create_table(
        "scheduled_tasks",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("kind", TASK_KIND, nullable=False),
        sa.Column("instruction", sa.Text(), nullable=False),
        sa.Column("skill_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("schedule_kind", TASK_SCHEDULE_KIND, nullable=False),
        sa.Column("rrule", sa.Text(), nullable=True),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", TASK_STATUS, nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "consecutive_failures", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("monitoring_target_url", sa.Text(), nullable=True),
        sa.Column("monitoring_fingerprint", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_scheduled_tasks_user_id_users"),
        sa.ForeignKeyConstraint(
            ["skill_id"], ["skills.id"], name="fk_scheduled_tasks_skill_id_skills"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_scheduled_tasks"),
    )
    # §4.2's second convention, via `UserScopedMixin`: every user-scoped table carries
    # an indexed `user_id`, independent of any composite index the table also wants.
    op.create_index("ix_scheduled_tasks_user_id", "scheduled_tasks", ["user_id"])
    op.create_index("ix_scheduled_tasks_user_id_status", "scheduled_tasks", ["user_id", "status"])
    op.create_index("ix_scheduled_tasks_next_run_at", "scheduled_tasks", ["next_run_at"])

    op.create_table(
        "task_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("scheduled_instant", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", TASK_RUN_STATUS, nullable=False),
        sa.Column("result_ref", sa.Text(), nullable=True),
        sa.Column("surfaced", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("credits_settled", sa.Numeric(18, 6), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["scheduled_tasks.id"], name="fk_task_runs_task_id_scheduled_tasks"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_task_runs"),
        sa.UniqueConstraint(
            "task_id", "scheduled_instant", name="uq_task_runs_task_id_scheduled_instant"
        ),
    )
    op.create_index("ix_task_runs_task_id_started_at", "task_runs", ["task_id", "started_at"])

    # -------------------------------------------------------------------- Council ---

    op.create_table(
        "council_sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("status", COUNCIL_STATUS, nullable=False),
        sa.Column("reasoning_effort", sa.Text(), nullable=False),
        sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("credits_reserved", sa.Numeric(18, 6), nullable=True),
        sa.Column("credits_settled", sa.Numeric(18, 6), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_council_sessions_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_council_sessions"),
    )
    op.create_index("ix_council_sessions_user_id", "council_sessions", ["user_id"])
    op.create_index(
        "ix_council_sessions_user_id_created_at", "council_sessions", ["user_id", "created_at"]
    )

    op.create_table(
        "council_takes",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("stage", COUNCIL_STAGE, nullable=False),
        sa.Column("agent_role", sa.Text(), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("generation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["council_sessions.id"],
            name="fk_council_takes_session_id_council_sessions",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_council_takes"),
    )
    op.create_index(
        "ix_council_takes_session_id_created_at", "council_takes", ["session_id", "created_at"]
    )

    # ------------------------------------------------------------- Deep Research ---

    op.create_table(
        "deep_research_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", DEEP_RESEARCH_STATUS, nullable=False),
        sa.Column("query", sa.Text(), nullable=False),
        sa.Column("plan", postgresql.JSONB(), nullable=True),
        sa.Column("batches_completed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("confidence", sa.Numeric(6, 5), nullable=True),
        sa.Column("stop_reason", DEEP_RESEARCH_STOP_REASON, nullable=True),
        sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("credits_reserved", sa.Numeric(18, 6), nullable=True),
        sa.Column("credits_settled", sa.Numeric(18, 6), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_deep_research_runs_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_deep_research_runs_thread_id_threads"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_deep_research_runs"),
    )
    op.create_index("ix_deep_research_runs_user_id", "deep_research_runs", ["user_id"])
    op.create_index(
        "ix_deep_research_runs_user_id_created_at", "deep_research_runs", ["user_id", "created_at"]
    )

    # ---------------------------------------------------------------- study groups ---

    op.create_table(
        "study_groups",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_study_groups_owner_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_study_groups"),
    )

    op.create_table(
        "study_group_members",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role", STUDY_GROUP_ROLE, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["study_groups.id"], name="fk_study_group_members_group_id_study_groups"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_study_group_members_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_study_group_members"),
        sa.UniqueConstraint("group_id", "user_id", name="uq_study_group_members_group_id_user_id"),
    )
    op.create_index("ix_study_group_members_user_id", "study_group_members", ["user_id"])

    op.create_table(
        "study_group_invites",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("token_hash", sa.Text(), nullable=False),
        sa.Column("role", STUDY_GROUP_INVITE_ROLE, nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("redeemed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("redeemed_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["study_groups.id"], name="fk_study_group_invites_group_id_study_groups"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name="fk_study_group_invites_created_by_users"
        ),
        sa.ForeignKeyConstraint(
            ["redeemed_by"], ["users.id"], name="fk_study_group_invites_redeemed_by_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_study_group_invites"),
        sa.UniqueConstraint("token_hash", name="uq_study_group_invites_token_hash"),
    )

    # --------------------------------------------------- existing-table additions ---

    op.add_column(
        "users",
        sa.Column(
            "council_reasoning_default",
            REASONING_TEMPERATURE,
            nullable=False,
            server_default="medium",
        ),
    )
    op.add_column("users", sa.Column("timezone", sa.Text(), nullable=True))
    op.add_column(
        "threads",
        sa.Column("shared_thread_id", postgresql.UUID(as_uuid=True), nullable=True),
    )

    # §18.9, Phase 10: the lightweight task shapes with no dedicated weight of their own.
    # Not used anywhere in this migration — Postgres refuses a new enum value inside the
    # transaction that added it (see migration 0007's own note).
    op.execute("ALTER TYPE credit_action ADD VALUE IF NOT EXISTS 'agent_task'")


def downgrade() -> None:
    op.drop_column("threads", "shared_thread_id")
    op.drop_column("users", "timezone")
    op.drop_column("users", "council_reasoning_default")
    # `REASONING_TEMPERATURE` is not dropped here: migration 0004 owns its lifecycle and
    # this migration only ever referenced it, never created it.

    op.drop_table("study_group_invites")
    op.drop_index("ix_study_group_members_user_id", table_name="study_group_members")
    op.drop_table("study_group_members")
    op.drop_table("study_groups")

    op.drop_index("ix_deep_research_runs_user_id_created_at", table_name="deep_research_runs")
    op.drop_index("ix_deep_research_runs_user_id", table_name="deep_research_runs")
    op.drop_table("deep_research_runs")

    op.drop_index("ix_council_takes_session_id_created_at", table_name="council_takes")
    op.drop_table("council_takes")
    op.drop_index("ix_council_sessions_user_id_created_at", table_name="council_sessions")
    op.drop_index("ix_council_sessions_user_id", table_name="council_sessions")
    op.drop_table("council_sessions")

    op.drop_index("ix_task_runs_task_id_started_at", table_name="task_runs")
    op.drop_table("task_runs")
    op.drop_index("ix_scheduled_tasks_next_run_at", table_name="scheduled_tasks")
    op.drop_index("ix_scheduled_tasks_user_id_status", table_name="scheduled_tasks")
    op.drop_index("ix_scheduled_tasks_user_id", table_name="scheduled_tasks")
    op.drop_table("scheduled_tasks")

    op.drop_index("ix_skill_publications_status", table_name="skill_publications")
    op.drop_table("skill_publications")
    op.drop_index("ix_skills_owner_user_id", table_name="skills")
    op.drop_table("skills")

    bind = op.get_bind()
    for enum in reversed(_ALL_ENUMS):
        enum.drop(bind, checkfirst=False)
    # `credit_action`'s new `agent_task` value is deliberately left in place, exactly as
    # migration 0007 leaves `not_checked_reason`'s: Postgres has no `ALTER TYPE ... DROP
    # VALUE`, and removing it would mean recreating the type against live data during a
    # rollback — the one moment §30.4 exists to keep safe. An unused enum member costs
    # nothing.
