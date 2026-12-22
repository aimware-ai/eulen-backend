"""Expand: `exams`

Revision ID: 0092
Revises: 0091
Created: 2026-12-22

**A person's own exam dates** (§32.130), on every plan: a title, the day, an optional start time,
the zone both are in, and the catalogue course the exam is of where it is of one. Keyed on its own
id, with §4.2's index on `user_id`; the id is also what a phone's calendar knows the event by.

**Nothing is backfilled.** An exam-preparation task's deadline (`scheduled_tasks.deadline_at`)
stays the task's: it names an instant and an instruction, not an exam.

**Expand-migrate-contract (§30.4).** A new table: the previous application version neither reads
nor writes it.

**Renderable offline.** One `CREATE TABLE` and one index.

**Rollback.** The downgrade drops the table, and every saved exam date with it; nothing else is
touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0092"
down_revision: str | None = "0091"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "exams",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("course_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("on_date", sa.Date(), nullable=False),
        sa.Column("at_time", sa.Time(), nullable=True),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_exams"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_exams_user_id_users"),
        sa.ForeignKeyConstraint(["course_id"], ["courses.id"], name="fk_exams_course_id_courses"),
    )
    op.create_index("ix_exams_user_id", "exams", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_exams_user_id", table_name="exams")
    op.drop_table("exams")
