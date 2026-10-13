"""Founder-decided agentic corrections, part two: immutable per-run reasoning, take order, and
the deadline lead time

Revision ID: 0025
Revises: 0024
Created: 2026-10-13

**Expand-only** (§30.4). Every statement adds a nullable column; nothing rewrites a live row, and
the previous application version runs unchanged against this schema — it never reads any of the
four, and every insert it makes leaves them null.

- **`deep_research_runs.reasoning_temperature`** and **`council_sessions.reasoning_temperature`**
  capture the reasoning dial at admission, so the calls an admitted run or session makes are the
  calls its whole hold covers (founder, 2026-10-13). Null on every existing row, which falls back
  to the live dial — the behaviour such a row always had.
- **`council_takes.position`** is a take or review's index within its stage, so the API orders a
  stage the way the reviews reference it ("Take N"). Null on existing rows; the single synthesis
  row is null by design.
- **`scheduled_tasks.deadline_lead_seconds`** is how far before `deadline_at` a one-shot prep runs.
  Null on existing rows, which reproduce their own behaviour: the prep ran at the deadline.

The rollback drops all four. A run's captured dial and a task's lead time are reconstructible only
from the user's current settings, which is the state before this migration.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "deep_research_runs",
        sa.Column("reasoning_temperature", sa.Text(), nullable=True),
    )
    op.add_column(
        "council_sessions",
        sa.Column("reasoning_temperature", sa.Text(), nullable=True),
    )
    op.add_column(
        "council_takes",
        sa.Column("position", sa.Integer(), nullable=True),
    )
    op.add_column(
        "scheduled_tasks",
        sa.Column("deadline_lead_seconds", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("scheduled_tasks", "deadline_lead_seconds")
    op.drop_column("council_takes", "position")
    op.drop_column("council_sessions", "reasoning_temperature")
    op.drop_column("deep_research_runs", "reasoning_temperature")
