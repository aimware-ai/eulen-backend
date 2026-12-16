"""Expand: a Deep Research run's activity trail

Revision ID: 0087
Revises: 0086
Created: 2026-12-15

A run shows its student what it is doing while it works — the sub-questions it set, what it is
searching for, the sources it read, a short note as each part of the work ends, and when it
starts writing — and a reopened page shows the same (`eulen/agent/trail.py`).

- **`deep_research_trail_items`**: one row per step, `(run_id, seq)` unique, which is also the
  order a run's trail is read and rewound in. `kind` is text, not a native enum, so a kind a later
  release adds is skipped by an earlier one rather than failing its read; `data` (jsonb) is the
  kind's own fields; `sub_question` and `document_id` are nullable. The foreign key to
  `deep_research_runs` cascades: a step means nothing without its run.
- **`deep_research_runs.trail_seq`** (integer, not null, default 0): the last position handed out,
  so a position deleted when a resumed run redoes its unfinished round is never handed out again.
  Every existing run reads as having a trail of nothing, which is the truth.

**Expand-only** (§30.4). A new table and a column with a server default: the previous application
version reads neither and runs unchanged.

**Renderable offline.** DDL only; `alembic upgrade --sql` shows it.

**Rollback.** The downgrade drops the table and the column. Every trail is lost; runs, reports and
their progress read exactly as they did before this revision.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0087"
down_revision: str | None = "0086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "deep_research_runs",
        sa.Column("trail_seq", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.create_table(
        "deep_research_trail_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("sub_question", sa.Integer(), nullable=True),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_deep_research_trail_items"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["deep_research_runs.id"],
            name="fk_deep_research_trail_items_run_id_deep_research_runs",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("run_id", "seq", name="uq_deep_research_trail_items_run_id_seq"),
    )


def downgrade() -> None:
    op.drop_table("deep_research_trail_items")
    op.drop_column("deep_research_runs", "trail_seq")
