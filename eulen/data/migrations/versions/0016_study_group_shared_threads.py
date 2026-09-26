"""Study-group shared threads — authorship, deletion, reports & the private-rung skip

Revision ID: 0016
Revises: 0015
Created: 2026-09-26

§16.5's shared thread, which migration 0009 made representable (`threads.shared_thread_id`)
and nothing could yet use. **Expand-only** (§30.4): one nullable column on each of two
existing tables, one partial index, one new table with its own enum type, and one
append-only enum value. Nothing here rewrites a live row.

- **`messages.author_user_id`** — who wrote each message. Null on every existing row, and
  null means the thread's creator, which is exactly true of every row written before this
  revision: until now no thread could hold anyone else's words. So there is no backfill,
  and the previous application version runs unchanged against this schema — it writes null
  and never reads the column.
- **`ix_threads_shared_thread_id_created_at`** — a group's shared threads, newest first.
  Partial on `shared_thread_id IS NOT NULL`, because nearly every thread is private.
- **`study_groups.deleted_at`** — §16.5's owner "delete", as a flag rather than a row
  deletion: nothing a student does destroys a row (§4.6), and the group's reports must
  outlive it.
- **`study_group_reports`** and **`study_group_report_resolution`** — §16.5's report →
  owner removal. No notification category is added: §17.4's six are decided.
- **`not_checked_reason` gains `shared_thread`** — the personal-material rung is skipped
  on a turn in a shared thread, because the answer is read by the whole group, and
  §10.1.1 records every skipped rung with its reason. Following migration 0007's note, the
  value is not *used* in this migration: Postgres refuses a new enum value inside the
  transaction that added it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REPORT_RESOLUTION = postgresql.ENUM(
    "member_removed",
    "dismissed",
    name="study_group_report_resolution",
    create_type=False,
)


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column("author_user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_messages_author_user_id_users", "messages", "users", ["author_user_id"], ["id"]
    )

    op.create_index(
        "ix_threads_shared_thread_id_created_at",
        "threads",
        ["shared_thread_id", "created_at"],
        postgresql_where=sa.text("shared_thread_id IS NOT NULL"),
    )

    op.add_column(
        "study_groups",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )

    REPORT_RESOLUTION.create(op.get_bind(), checkfirst=False)
    op.create_table(
        "study_group_reports",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reporter_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reported_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("resolution", REPORT_RESOLUTION, nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["study_groups.id"], name="fk_study_group_reports_group_id_study_groups"
        ),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_study_group_reports_message_id_messages"
        ),
        sa.ForeignKeyConstraint(
            ["reporter_user_id"],
            ["users.id"],
            name="fk_study_group_reports_reporter_user_id_users",
        ),
        sa.ForeignKeyConstraint(
            ["reported_user_id"],
            ["users.id"],
            name="fk_study_group_reports_reported_user_id_users",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_study_group_reports"),
        sa.UniqueConstraint(
            "message_id",
            "reporter_user_id",
            name="uq_study_group_reports_message_id_reporter_user_id",
        ),
    )
    op.create_index(
        "ix_study_group_reports_group_id_created_at",
        "study_group_reports",
        ["group_id", "created_at"],
    )

    op.execute("ALTER TYPE not_checked_reason ADD VALUE IF NOT EXISTS 'shared_thread'")


def downgrade() -> None:
    # The `not_checked_reason` value added above is deliberately left in place, as
    # migration 0007 leaves its own: Postgres has no `ALTER TYPE ... DROP VALUE`, and the
    # type itself goes with migration 0006's downgrade.
    op.drop_index("ix_study_group_reports_group_id_created_at", table_name="study_group_reports")
    op.drop_table("study_group_reports")
    REPORT_RESOLUTION.drop(op.get_bind(), checkfirst=False)

    op.drop_column("study_groups", "deleted_at")

    op.drop_index("ix_threads_shared_thread_id_created_at", table_name="threads")

    op.drop_constraint("fk_messages_author_user_id_users", "messages", type_="foreignkey")
    op.drop_column("messages", "author_user_id")
