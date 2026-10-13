"""Agent runs: checkpoints, leases, cancellation requests and a position on every Council take

Revision ID: 0024
Revises: 0023
Created: 2026-10-13

**Expand-only** (§30.4). Every statement adds; the previous application version runs unchanged
against this schema, because it never reads a new column and every insert it makes is covered by
a server default or a null.

- **`deep_research_runs.checkpoint`** — what a run has done so far, written in the same
  transaction as each round it finishes, so a run that is interrupted resumes from its last round
  rather than from its plan (`eulen/agent/checkpoint.py`). Null on a run that has not started.
- **`deep_research_runs` / `council_sessions` `.lease_token`, `.lease_expires_at`** — the claim one
  executor holds on a run. Every write an executor makes about the run is fenced by the token, so
  an executor that stalled and was replaced can no longer change it (`eulen/agent/runs.py`).
- **`.cancel_requested_at`** — a student's Cancel, recorded as a request that the executor
  finalises, rather than as a status the executor then has to overwrite. Cancellation and the
  delivery of a report are decided under one row lock, so exactly one of them wins.
- **`.dispatches`** — how many times the run has been handed to the queue, which names the job
  (`run_deep_research:{id}:{n}`): the first dispatch and a recovery sweep's are different jobs,
  and one dispatch retried is the same job.
- **`council_takes.position`** — which panelist a take or review belongs to. A take is stored the
  moment it completes, and resumed from, so it needs an identity; it also gives a deliberation a
  stable order, which `created_at` could not (every row of one transaction shares its instant).
  Existing rows are numbered in the order they were created within their session and stage.
- **`deep_research_stop_reason = 'search_ceiling'`** — a run that ended because its search
  allowance was spent, which is neither saturation nor the batch ceiling.
- **`ix_*_status`** — the recovery sweep's query.

The rollback drops all of it except the enum value, which Postgres cannot remove from a type;
a value nothing writes after the rollback is inert.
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

_RUN_TABLES = ("deep_research_runs", "council_sessions")


def upgrade() -> None:
    # Expand-only and needs no backfill, so it is backward-compatible with the previous version
    # (see 0007, which does the same).
    op.execute("ALTER TYPE deep_research_stop_reason ADD VALUE IF NOT EXISTS 'search_ceiling'")

    op.add_column("deep_research_runs", sa.Column("checkpoint", postgresql.JSONB(), nullable=True))
    for table in _RUN_TABLES:
        op.add_column(table, sa.Column("cancel_requested_at", sa.DateTime(timezone=True)))
        op.add_column(table, sa.Column("lease_token", postgresql.UUID(as_uuid=True)))
        op.add_column(table, sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
        op.add_column(
            table,
            sa.Column("dispatches", sa.Integer(), server_default=sa.text("0"), nullable=False),
        )
        op.create_index(f"ix_{table}_status", table, ["status"])

    op.add_column(
        "council_takes",
        sa.Column("position", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.execute(
        """
        UPDATE council_takes
        SET position = numbered.position
        FROM (
            SELECT id,
                   row_number() OVER (
                       PARTITION BY session_id, stage ORDER BY created_at, id
                   ) - 1 AS position
            FROM council_takes
        ) AS numbered
        WHERE council_takes.id = numbered.id
        """
    )
    op.create_unique_constraint(
        "uq_council_takes_session_id_stage_position",
        "council_takes",
        ["session_id", "stage", "position"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_council_takes_session_id_stage_position", "council_takes", type_="unique"
    )
    op.drop_column("council_takes", "position")
    for table in _RUN_TABLES:
        op.drop_index(f"ix_{table}_status", table_name=table)
        op.drop_column(table, "dispatches")
        op.drop_column(table, "lease_expires_at")
        op.drop_column(table, "lease_token")
        op.drop_column(table, "cancel_requested_at")
    op.drop_column("deep_research_runs", "checkpoint")
