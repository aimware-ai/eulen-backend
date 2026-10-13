"""Founder-decided agentic corrections: a Deep Research checkpoint, and a Council context thread

Revision ID: 0024
Revises: 0023
Created: 2026-10-13

**Expand-only** (§30.4). Both statements add a nullable column; nothing rewrites a live row,
and the previous application version runs unchanged against this schema — it never reads either
column, and every insert it makes leaves them null.

- **`deep_research_runs.checkpoint`** — everything a partially-run Deep Research run needs to
  continue where it stopped (founder, 2026-10-13; §12.3's "durable, resumable"). Written after
  each batch so a run a worker picked up after a crash or a deploy resumes rather than starting
  over, making no call it had already made and delivering nothing twice. Null on every existing
  row, which is the state before this migration: a run already in flight has nothing checkpointed
  and restarts, exactly as it did.
- **`council_sessions.thread_id`** — the conversation a Council session was asked to deliberate
  in the context of, or null for a bare question (founder, 2026-10-13). Null on every existing
  row, which is what a session posed as a question is.

The rollback drops both. A checkpoint is reconstructible only by re-running the research, which
is the state before this migration; a Council session's optional context thread is lost.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "deep_research_runs",
        sa.Column("checkpoint", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "council_sessions",
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("council_sessions", "thread_id")
    op.drop_column("deep_research_runs", "checkpoint")
