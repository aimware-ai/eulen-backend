"""Skills become Eulen's own library: the tables go, and rows name skills by identifier

Revision ID: 0060
Revises: 0059
Created: 2026-11-12

**Why** (founder decision 2026-11-12, `EULEN_BACKEND_ARCHITECTURE.md` §32.112). Every skill is
now written and owned by Eulen and declared in code (`eulen/services/skills.py`); no student
creates, edits, publishes or adopts one. So `skills` and `skill_publications` have nothing left
to hold, and the three places that pointed into them by key — a task's `skill_id`, a queued
turn's `skill_id` and a card set's never-written `source_skill_id` — become `skills text[]`:
the identifiers the library declares, read back leniently so a skill Eulen later retires leaves
the rows that named it intact. The rows that carry a choice or record what was followed gain the
same column: a message (what the student attached; what an answer followed), a Council session
and an assistant edit request (what was asked, and once decided, what was applied).

**Two enum labels are renamed, never re-added.** `model_purpose.skill_suggestion` named the
agent-created suggestions the redesign removed; the purpose is now the standalone selection call,
`skill_selection`. `card_set_creator.skill` labelled sets the platform generated, which no skill
produced; it is `generated`, now that a set can also *follow* a skill. No row ever carried the
first; a generated set's rows keep their meaning under the second.

**No data is preserved, by founder decision**: Eulen has not launched (2026-11-07), so there is
no student skill, publication or task choice to carry across.

**The rollback** restores the schema 0059 left: the two tables and their enums, empty, and the
three key columns, null. The labels are renamed back. The `skills` columns are dropped with what
they held, which a rollback of a schema nothing has run against loses nothing of.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0060"
down_revision: str | None = "0059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SKILL_COLUMNS: tuple[tuple[str, str, bool], ...] = (
    ("messages", "skills", False),
    ("turn_requests", "skills", False),
    ("scheduled_tasks", "skills", False),
    ("council_sessions", "skills", False),
    ("council_sessions", "applied_skills", True),
    ("card_sets", "skills", False),
    ("document_edit_requests", "skills", False),
    ("document_edit_requests", "applied_skills", True),
)
"""Every identifier column this revision adds: (table, column, nullable). A nullable one is a
choice not yet made; the rest default to the empty list, which is what every existing row holds."""

SKILL_PROVENANCE = postgresql.ENUM(
    "platform", "agent_created", "user_created", name="skill_provenance", create_type=False
)
SKILL_STATUS = postgresql.ENUM("active", "dormant", name="skill_status", create_type=False)
SKILL_PUBLICATION_STATUS = postgresql.ENUM(
    "pending", "listed", "rejected", name="skill_publication_status", create_type=False
)


def upgrade() -> None:
    op.execute("ALTER TYPE model_purpose RENAME VALUE 'skill_suggestion' TO 'skill_selection'")
    op.execute("ALTER TYPE card_set_creator RENAME VALUE 'skill' TO 'generated'")

    op.drop_constraint("fk_scheduled_tasks_skill_id_skills", "scheduled_tasks", type_="foreignkey")
    op.drop_column("scheduled_tasks", "skill_id")
    op.drop_column("turn_requests", "skill_id")
    op.drop_column("card_sets", "source_skill_id")

    for table, column, nullable in _SKILL_COLUMNS:
        op.add_column(
            table,
            sa.Column(
                column,
                postgresql.ARRAY(sa.Text()),
                server_default=None if nullable else sa.text("'{}'"),
                nullable=nullable,
            ),
        )

    op.drop_index("ix_skill_publications_status", table_name="skill_publications")
    op.drop_table("skill_publications")
    op.drop_index("ix_skills_owner_user_id", table_name="skills")
    op.drop_table("skills")
    bind = op.get_bind()
    for enum in (SKILL_PUBLICATION_STATUS, SKILL_STATUS, SKILL_PROVENANCE):
        enum.drop(bind, checkfirst=False)


def downgrade() -> None:
    bind = op.get_bind()
    for enum in (SKILL_PROVENANCE, SKILL_STATUS, SKILL_PUBLICATION_STATUS):
        enum.create(bind, checkfirst=False)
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

    for table, column, _nullable in reversed(_SKILL_COLUMNS):
        op.drop_column(table, column)

    op.add_column(
        "card_sets", sa.Column("source_skill_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "turn_requests", sa.Column("skill_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "scheduled_tasks", sa.Column("skill_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        "fk_scheduled_tasks_skill_id_skills", "scheduled_tasks", "skills", ["skill_id"], ["id"]
    )

    op.execute("ALTER TYPE card_set_creator RENAME VALUE 'generated' TO 'skill'")
    op.execute("ALTER TYPE model_purpose RENAME VALUE 'skill_selection' TO 'skill_suggestion'")
