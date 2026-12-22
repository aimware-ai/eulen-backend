"""Expand: a student or lecturer whose university is not in the catalogue

Revision ID: 0091
Revises: 0090
Created: 2026-12-22

**The profile** (§5.4, §32.24, founder decision of 2026-12-22). A student or lecturer whose
university the catalogue does not hold may finish setup by saying so: `users.university_unlisted`.
They then owe no university and no major; a student still owes the year of study.
`ck_users_unlisted_university_alone`: it is never held beside a university, and only by a student
or a lecturer.

**Expand-only** (§30.4). Every existing account reads as not having said it.

**Renderable offline.** DDL only.

**Rollback.** The downgrade drops the constraint and the column. A student or lecturer who said
their university is unlisted then reads as owing it, and setup asks again.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0091"
down_revision: str | None = "0090"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "university_unlisted", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.create_check_constraint(
        "unlisted_university_alone",
        "users",
        # `role IS NOT NULL` first: `IN` on a null role is null, which a check lets through.
        "NOT university_unlisted OR (university_id IS NULL "
        "AND role IS NOT NULL AND role IN ('student', 'lecturer'))",
    )


def downgrade() -> None:
    op.drop_constraint("unlisted_university_alone", "users", type_="check")
    op.drop_column("users", "university_unlisted")
