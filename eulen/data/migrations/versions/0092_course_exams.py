"""Expand: the exam dates a student records for their courses

Revision ID: 0092
Revises: 0091
Created: 2026-12-22

**`course_exams`** (§32.130, founder decision of 2026-12-22): one row per student, catalogue course
and day they sit an exam in it. A date and nothing else, unique per student, course and day, read
soonest first from the student's today (`ix_course_exams_user_id_exam_on`) by the Dashboard's
countdown and by the course's own page.

**Expand-only** (§30.4). A new table nothing reads before this release.

**Renderable offline.** One `CREATE TABLE` and two indexes; `alembic upgrade --sql` shows them.

**Rollback.** The downgrade drops the table. Every recorded exam date is lost, and the Dashboard and
course pages show no countdown, as before this revision; nothing else is touched.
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
        "course_exams",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("course_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("exam_on", sa.Date(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_course_exams"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_course_exams_user_id_users"),
        sa.ForeignKeyConstraint(
            ["course_id"], ["courses.id"], name="fk_course_exams_course_id_courses"
        ),
        sa.UniqueConstraint(
            "user_id", "course_id", "exam_on", name="uq_course_exams_user_id_course_id_exam_on"
        ),
    )
    op.create_index("ix_course_exams_user_id", "course_exams", ["user_id"])
    op.create_index("ix_course_exams_user_id_exam_on", "course_exams", ["user_id", "exam_on"])


def downgrade() -> None:
    op.drop_index("ix_course_exams_user_id_exam_on", table_name="course_exams")
    op.drop_index("ix_course_exams_user_id", table_name="course_exams")
    op.drop_table("course_exams")
