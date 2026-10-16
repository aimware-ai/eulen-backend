"""Council: the conversation a session was grounded in, as the region C it was admitted with

Revision ID: 0025
Revises: 0024
Created: 2026-10-13

**Expand-only** (§30.4). One nullable column; nothing rewrites a live row, and the previous
application version runs unchanged against this schema — it never reads the column, and every
insert it makes leaves it null.

- **`council_sessions.context`** — the recent messages of the thread a student grounded a Council
  session in (founder, 2026-10-13; §13.2), read once at admission, sized into the session's hold
  and replayed by every call and every resumed attempt. Null on every existing row, which is
  what a session posed as a bare question is. Council still carries no `thread_id` (§13.1): it
  stores what the thread said, not a link to it.

The rollback drops the column. A session in flight across it is resumed without the context it
was admitted with; one that has finished loses only the record of what it was asked against.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "council_sessions",
        sa.Column("context", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("council_sessions", "context")
