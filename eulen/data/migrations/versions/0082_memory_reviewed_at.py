"""Expand: when the memory store's consolidation last read each fact

Revision ID: 0082
Revises: 0081
Created: 2026-12-12

Founder decision, 2026-12-12 (`EULEN_BACKEND_ARCHITECTURE.md` §11.3): a student's memory is
reviewed now and then as a whole, so facts that say the same thing, a fact a newer one
contradicts, and a fact about something dated that has passed are retired, which the per-turn
judge cannot see because it compares a message against the ten facts closest to it.

- **`user_memories.reviewed_at`** (timestamptz, nullable): when the review last read the fact as
  it now reads. Null on every existing row, which is the truth — none has been reviewed — and
  what makes a store with enough facts due for its first review on the student's next turn.

**Expand-only** (§30.4). A nullable column with no default: the previous application version
neither reads nor writes it and runs unchanged against this schema. No index: the column is read
only with the student's own facts, which `ix_user_memories_user_id_status` already finds.

**Renderable offline.** DDL only; `alembic upgrade --sql` shows it.

**Rollback.** The downgrade drops the column. Every fact is untouched; what is lost is only when
each was last reviewed, so the next review after a re-upgrade reads every fact again.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0082"
down_revision: str | None = "0081"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_memories", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("user_memories", "reviewed_at")
