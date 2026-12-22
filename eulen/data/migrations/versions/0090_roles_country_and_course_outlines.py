"""Expand: the three roles, country and year of study, and what the catalogue knows of a course

Revision ID: 0090
Revises: 0089
Created: 2026-12-21

**Roles** (founder decision, 2026-12-21, §5.5). `user_role` becomes `student`, `lecturer` and
`researcher`. `RENAME VALUE` rewrites the label in the type's catalog entry, so every account that
said it teaches reads as a lecturer at once, with no table rewrite (as 0057 did for the plans).

**The profile** (§5.4, §32.24).

- `users.country`: ISO 3166-1 alpha-2, picked in the first step of setup.
- `users.academic_year`: the year of study a student is in, 1 to 6.
- `ck_users_major_needs_university`: a major is never held without a university. Accounts that
  held one alone have it cleared here, because what they typed named no programme.
- `ck_users_studies_fit_role`: a lecturer holds no major, and only a student holds a year. The
  majors of accounts that said they teach are cleared.

Both clears stamp `context_changed_at`, as `service.apply_profile_edit` does, so a memory job
running across the migration files nothing under the major that has gone.

**The catalogue** (§32.127). `universities.logo` is the key of the logo a client ships and
`universities.grading` how the university marks. A course may now be known by one name only, in
the language its university published it (`ck_courses_named`); it gains `credit_hours`,
`prerequisites` (codes of its own university) and `outline` (description, topics, outcomes,
textbooks and assessment, as published). `programme_courses.elective` says whether the plan
requires it, where the plan says. `catalogue_imports` holds the digest of the catalogue last
loaded, so a release loads it once.

**Expand-only** (§30.4), apart from the label's rename.

**Renderable offline.** DDL and two plain updates.

**Rollback.** The downgrade drops the columns and the table and names the label back. Researchers
have no role before this revision, so they read as having chosen none; a course known only in
Arabic takes that name as its English one, which the earlier version requires. The cleared majors
are not restored. Postgres cannot drop an enum label, so `researcher` stays in the type, unused.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0090"
down_revision: str | None = "0089"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE user_role RENAME VALUE 'teacher' TO 'lecturer'")
    op.execute("ALTER TYPE user_role ADD VALUE IF NOT EXISTS 'researcher'")

    op.add_column("users", sa.Column("country", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("academic_year", sa.SmallInteger(), nullable=True))
    op.execute(
        "UPDATE users SET major_id = NULL, context_changed_at = now() "
        "WHERE major_id IS NOT NULL AND (university_id IS NULL OR role = 'lecturer')"
    )
    op.create_check_constraint("academic_year_in_range", "users", "academic_year BETWEEN 1 AND 6")
    op.create_check_constraint(
        "major_needs_university", "users", "major_id IS NULL OR university_id IS NOT NULL"
    )
    op.create_check_constraint(
        "studies_fit_role",
        "users",
        "(major_id IS NULL OR role IS DISTINCT FROM 'lecturer') "
        "AND (academic_year IS NULL OR role IS NOT DISTINCT FROM 'student')",
    )

    op.add_column("universities", sa.Column("logo", sa.Text(), nullable=True))
    op.add_column("universities", sa.Column("grading", postgresql.JSONB(), nullable=True))

    op.alter_column("courses", "name_en", existing_type=sa.Text(), nullable=True)
    op.alter_column("courses", "name_ar", existing_type=sa.Text(), nullable=True)
    op.create_check_constraint("named", "courses", "name_en IS NOT NULL OR name_ar IS NOT NULL")
    op.add_column("courses", sa.Column("credit_hours", sa.Numeric(4, 2), nullable=True))
    op.add_column(
        "courses",
        sa.Column(
            "prerequisites",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
    )
    op.add_column("courses", sa.Column("outline", postgresql.JSONB(), nullable=True))
    op.add_column("programme_courses", sa.Column("elective", sa.Boolean(), nullable=True))

    op.create_table(
        "catalogue_imports",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("source", name="pk_catalogue_imports"),
    )


def downgrade() -> None:
    op.drop_table("catalogue_imports")
    op.drop_column("programme_courses", "elective")
    op.drop_column("courses", "outline")
    op.drop_column("courses", "prerequisites")
    op.drop_column("courses", "credit_hours")
    op.drop_constraint("named", "courses", type_="check")
    op.execute("UPDATE courses SET name_en = name_ar WHERE name_en IS NULL")
    op.execute("UPDATE courses SET name_ar = name_en WHERE name_ar IS NULL")
    op.alter_column("courses", "name_ar", existing_type=sa.Text(), nullable=False)
    op.alter_column("courses", "name_en", existing_type=sa.Text(), nullable=False)
    op.drop_column("universities", "grading")
    op.drop_column("universities", "logo")

    op.drop_constraint("studies_fit_role", "users", type_="check")
    op.drop_constraint("major_needs_university", "users", type_="check")
    op.drop_constraint("academic_year_in_range", "users", type_="check")
    op.drop_column("users", "academic_year")
    op.drop_column("users", "country")
    # Compared as text: the label may have been added in this same transaction, where Postgres
    # refuses to use it as a value of the type.
    op.execute("UPDATE users SET role = NULL WHERE role::text = 'researcher'")
    op.execute("ALTER TYPE user_role RENAME VALUE 'lecturer' TO 'teacher'")
