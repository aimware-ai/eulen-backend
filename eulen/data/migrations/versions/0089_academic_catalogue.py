"""Expand: the academic catalogue — programmes, courses, the courses of each programme — and the
course a student's files, card sets, conversations and tasks belong to

Revision ID: 0089
Revises: 0088
Created: 2026-12-20

The catalogue is reference data the founders supply and `python -m eulen.accounts.catalogue`
imports (`eulen/accounts/catalogue.py`); nothing a student types creates a row in it.

- **`programmes`**: one major as one university offers it, `(university_id, major_id)` unique,
  with the faculty's names where the catalogue gives them.
- **`courses`**: one course of one university. Both names are required; `code` is the
  university's own where it has one, unique within the university; `match_key` is the normalised
  English name, unique within the university among courses without a code, so such a course is
  still found again by the next import; `search_key` is both names and the code, normalised, which
  is what a search matches. `withdrawn_at` marks a course a later import no longer lists: it
  stays, because a student's files and cards may name it, and it leaves the catalogue's listings.
- **`programme_courses`**: the courses of a programme, with the year and semester of the study
  plan where the catalogue gives them. Cascades from both sides; nothing else references it.
- **`course_id`** on `library_items`, `card_sets`, `threads` and `scheduled_tasks`: nullable, no
  cascade, indexed with the owner for the course page's listings.

**Expand-only** (§30.4). New tables and nullable columns: the previous application version reads
none of them and runs unchanged.

**Renderable offline.** DDL only; `alembic upgrade --sql` shows it.

**Rollback.** The downgrade drops the four columns and the three tables. Which course a file, a
card set, a conversation or a task belonged to is lost; the rows themselves read as they did
before this revision. Universities and majors the catalogue curated stay curated.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0089"
down_revision: str | None = "0088"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COURSE_LINKS = ("library_items", "card_sets", "threads", "scheduled_tasks")
"""The tables whose rows may belong to a course. Each has a `user_id` owner column."""


def upgrade() -> None:
    op.create_table(
        "programmes",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("university_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("major_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("faculty_en", sa.Text(), nullable=True),
        sa.Column("faculty_ar", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_programmes"),
        sa.ForeignKeyConstraint(
            ["university_id"], ["universities.id"], name="fk_programmes_university_id_universities"
        ),
        sa.ForeignKeyConstraint(["major_id"], ["majors.id"], name="fk_programmes_major_id_majors"),
        sa.UniqueConstraint(
            "university_id", "major_id", name="uq_programmes_university_id_major_id"
        ),
    )
    op.create_table(
        "courses",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("university_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("code", sa.Text(), nullable=True),
        sa.Column("name_en", sa.Text(), nullable=False),
        sa.Column("name_ar", sa.Text(), nullable=False),
        sa.Column("match_key", sa.Text(), nullable=False),
        sa.Column("search_key", sa.Text(), nullable=False),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_courses"),
        sa.ForeignKeyConstraint(
            ["university_id"], ["universities.id"], name="fk_courses_university_id_universities"
        ),
    )
    op.create_index(
        "uq_courses_university_id_match_key",
        "courses",
        ["university_id", "match_key"],
        unique=True,
        postgresql_where=sa.text("code IS NULL"),
    )
    op.create_index(
        "uq_courses_university_id_code",
        "courses",
        ["university_id", "code"],
        unique=True,
        postgresql_where=sa.text("code IS NOT NULL"),
    )
    op.create_table(
        "programme_courses",
        sa.Column("programme_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("course_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("year", sa.SmallInteger(), nullable=True),
        sa.Column("semester", sa.SmallInteger(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("programme_id", "course_id", name="pk_programme_courses"),
        sa.ForeignKeyConstraint(
            ["programme_id"],
            ["programmes.id"],
            name="fk_programme_courses_programme_id_programmes",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["course_id"],
            ["courses.id"],
            name="fk_programme_courses_course_id_courses",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("year BETWEEN 1 AND 7", name="ck_programme_courses_year_in_range"),
        sa.CheckConstraint(
            "semester BETWEEN 1 AND 3", name="ck_programme_courses_semester_in_range"
        ),
    )
    op.create_index("ix_programme_courses_course_id", "programme_courses", ["course_id"])
    for table in COURSE_LINKS:
        op.add_column(table, sa.Column("course_id", postgresql.UUID(as_uuid=True), nullable=True))
        op.create_foreign_key(
            f"fk_{table}_course_id_courses", table, "courses", ["course_id"], ["id"]
        )
        op.create_index(
            f"ix_{table}_user_id_course_id",
            table,
            ["user_id", "course_id"],
            postgresql_where=sa.text("course_id IS NOT NULL"),
        )


def downgrade() -> None:
    for table in reversed(COURSE_LINKS):
        op.drop_index(f"ix_{table}_user_id_course_id", table_name=table)
        op.drop_constraint(f"fk_{table}_course_id_courses", table, type_="foreignkey")
        op.drop_column(table, "course_id")
    op.drop_index("ix_programme_courses_course_id", table_name="programme_courses")
    op.drop_table("programme_courses")
    op.drop_index("uq_courses_university_id_code", table_name="courses")
    op.drop_index("uq_courses_university_id_match_key", table_name="courses")
    op.drop_table("courses")
    op.drop_table("programmes")
