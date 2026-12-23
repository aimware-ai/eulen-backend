"""Expand: pages read, and the study reminder (§32.142)

Revision ID: 0102
Revises: 0095
Created: 2026-12-23

**`page_reads`** holds each page a student has read in one of their own files and when they last
did; **`daily_activity.pages_read`** the pages of a day on which there were enough to count towards
the streak (§17.2). **Nothing is backfilled**: a stored reading position is one page and says
nothing of how many were read, and days before this keep the rule they were counted by.

**`users.study_reminder_time`** is the time of day a student asked to be reminded to study, null for
every account until its owner chooses one; its partial index serves the sweep that sends them.
**`notification_category` gains `study_reminder`**, the category it is sent as.

**The parent is main's head when this was written.** 0096 to 0101 belong to branches not yet merged;
whichever of them lands first, `down_revision` here becomes the head at that moment.

**Expand-migrate-contract (§30.4).** A new table, columns the previous version neither reads nor
writes, and an enum value it never raises.

**Renderable offline.** DDL only.

**Rollback.** The downgrade drops the table, the columns and the index, and deletes the days that
only reading counted: the older rule never counted them. The enum value stays, as every added value
does (0007), because Postgres cannot drop one; stored reminders go, because the older application
cannot read the category.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0102"
down_revision: str | None = "0095"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE notification_category ADD VALUE IF NOT EXISTS 'study_reminder'")
    op.create_table(
        "page_reads",
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("document_id", "user_id", "page", name="pk_page_reads"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_page_reads_user_id_users"),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_page_reads_document_id_corpus_documents",
        ),
        sa.CheckConstraint("page >= 1", name="page_is_positive"),
    )
    op.create_index("ix_page_reads_user_id", "page_reads", ["user_id"])
    op.add_column(
        "daily_activity",
        sa.Column("pages_read", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("users", sa.Column("study_reminder_time", sa.Time(), nullable=True))
    op.create_index(
        "ix_users_timezone_study_reminder_time",
        "users",
        ["timezone", "study_reminder_time"],
        postgresql_where=sa.text("study_reminder_time IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE category::text = 'study_reminder'")
    op.execute("DELETE FROM notification_preferences WHERE category::text = 'study_reminder'")
    op.drop_index("ix_users_timezone_study_reminder_time", table_name="users")
    op.drop_column("users", "study_reminder_time")
    op.execute("DELETE FROM daily_activity WHERE turns = 0 AND cards_reviewed = 0")
    op.drop_column("daily_activity", "pages_read")
    op.drop_index("ix_page_reads_user_id", table_name="page_reads")
    op.drop_table("page_reads")
