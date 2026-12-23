"""Expand: card sets shared with study groups

Revision ID: 0103
Revises: 0102
Created: 2026-12-23

**`study_group_card_sets`**: which card sets are shared with which group, and by whom (§16.5.2).
Deleting the set takes the row with it.

**`study_group_events.card_set_id`** and two kinds, `card_set_shared` and `card_set_unshared`: the
group's history says what was shared and by whom, as it does for a conversation. The id is not a
foreign key, because the history outlives a set its owner deletes.

**Expand-only (§30.4).** A table, a nullable column and two enum values. The previous application
version writes none of them, and reads an event kind it does not know (`read_tolerant_enum`).
`ADD VALUE` is allowed in the migration's transaction because nothing here writes the values.

**Renderable offline.** DDL only.

**Rollback.** The downgrade stops every share: the sets, and the copies members took, are ordinary
card sets and stay. The history keeps that a set was shared, and loses which. The two labels stay on
the type: Postgres cannot remove one.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0103"
down_revision: str | None = "0102"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "study_group_card_sets",
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("card_set_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("shared_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("group_id", "card_set_id", name="pk_study_group_card_sets"),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["study_groups.id"],
            name="fk_study_group_card_sets_group_id_study_groups",
        ),
        sa.ForeignKeyConstraint(
            ["card_set_id"],
            ["card_sets.id"],
            name="fk_study_group_card_sets_card_set_id_card_sets",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["shared_by"], ["users.id"], name="fk_study_group_card_sets_shared_by_users"
        ),
    )
    op.create_index(
        "ix_study_group_card_sets_card_set_id", "study_group_card_sets", ["card_set_id"]
    )
    op.create_index("ix_study_group_card_sets_shared_by", "study_group_card_sets", ["shared_by"])
    op.add_column(
        "study_group_events",
        sa.Column("card_set_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.execute("ALTER TYPE study_group_event_kind ADD VALUE IF NOT EXISTS 'card_set_shared'")
    op.execute("ALTER TYPE study_group_event_kind ADD VALUE IF NOT EXISTS 'card_set_unshared'")


def downgrade() -> None:
    op.drop_column("study_group_events", "card_set_id")
    op.drop_table("study_group_card_sets")
