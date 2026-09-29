"""Anchor a remembered fact to the university and major it was learned under

Revision ID: 0019
Revises: 0018
Created: 2026-09-29

**Four nullable columns, expand-only** (§30.4). Nothing rewrites a live row, no column is
renamed or dropped, and the previous application version runs unchanged against this schema:
it never reads the new columns, and it inserts `user_memories` and updates `users` without
them, which is what null means.

- **`user_memories.university_id` and `user_memories.major_id`** — the academic context a
  fact depends on (§11.7). A fact anchored to a university is applied only while the
  student's profile names that same university; a null axis applies whatever the profile
  says. Foreign keys onto the reference entities with no cascade, because a reference
  entity is never deleted (§4.2) and an anchor that silently became null would turn a
  specific fact into a universal one.
- **`users.context_changed_at`** — when the student's university or major last changed to a
  different entity. The memory extraction job runs after a turn and anchors what it learns
  to the profile as it stands when it runs; a message that predates this instant was
  written under a context the profile no longer names, so the job declines its facts
  rather than anchoring them to the wrong one.
- **`user_memories.edited_by_student_at`** — when the student last corrected a fact or
  changed what it depends on. With `source_turn_id` it decides which facts the extraction
  judge may supersede to stay within the per-user ceiling: only one the system wrote and the
  student never touched (§11.5, §32.77). Null on every existing row, which makes every fact
  Eulen learned evictable exactly as before and leaves every student-written one protected.

**No backfill, and that is a statement about what null means rather than an omission.**
Every existing fact was written when no anchor was recorded, and none can be inferred
without guessing: a fact's text does not say which reference entity it is about, and a
name typed by one student is spelled differently by the next (§4.2's `ReferenceResolver`
exists because of that). A null anchor is exactly how those rows have always behaved — they
apply in every context — so the migration changes nothing for them. A student who wants an
old fact tied to their present context does it from the memory panel, which shows every
stored fact and what it applies to (`PATCH /v1/memories/{id}`).

The rollback drops all four. Any anchor written while the columns existed is lost, and a
fact that was tied to a context applies in every context again: the honest degradation,
since without the columns there is nowhere to say what it depended on, and the alternative
— deleting or superseding those rows — would destroy facts the student never asked to lose.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("context_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "user_memories",
        sa.Column("university_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "user_memories",
        sa.Column("major_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "user_memories",
        sa.Column("edited_by_student_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_user_memories_university_id_universities",
        "user_memories",
        "universities",
        ["university_id"],
        ["id"],
    )
    op.create_foreign_key(
        "fk_user_memories_major_id_majors",
        "user_memories",
        "majors",
        ["major_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_user_memories_major_id_majors", "user_memories", type_="foreignkey")
    op.drop_constraint(
        "fk_user_memories_university_id_universities", "user_memories", type_="foreignkey"
    )
    op.drop_column("user_memories", "edited_by_student_at")
    op.drop_column("user_memories", "major_id")
    op.drop_column("user_memories", "university_id")
    op.drop_column("users", "context_changed_at")
