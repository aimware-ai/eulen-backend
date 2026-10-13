"""Agentic-boundary corrections — Council ordering & call ids, and idempotency keys

Revision ID: 0024
Revises: 0023
Created: 2026-10-13

Four columns and one enum value Phase 10's surfaces needed and did not have, all
expand-only (§30.4):

1. **`council_takes.ordinal`** — a stage's rows are written in one transaction and so
   share its `created_at`, which left the read order to the database. The ordinal is the
   order the model produced the stage's calls in (§13.2).
2. **`council_takes.generation_id` → `provider_request_id` (uuid → text)** — the column
   held a locally-minted uuid that named no call; it now holds the provider's own request
   id, the same identifier the ledger's cost row carries (§13.2, §25.2).
3. **`deep_research_runs.idempotency_key` and `council_sessions.idempotency_key`** —
   `Idempotency-Key` on the two cost-incurring start routes (§26.3), unique per student so
   a resend finds the run it already started rather than opening and holding for a second.
4. **`model_purpose` gains `deep_research_round`** — a research batch is not a plan, and
   §25.2's ledger should say which (§12.3). Append-only, and not used in this migration
   (Postgres refuses a new enum value inside the transaction that added it).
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
    # ---------------------------------------------------------------- Council ---

    op.add_column(
        "council_takes",
        sa.Column("ordinal", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    # Rename before the type change, so the `USING` cast names the column's new name.
    op.alter_column("council_takes", "generation_id", new_column_name="provider_request_id")
    op.alter_column(
        "council_takes",
        "provider_request_id",
        existing_type=postgresql.UUID(as_uuid=True),
        type_=sa.Text(),
        existing_nullable=True,
        postgresql_using="provider_request_id::text",
    )

    # ------------------------------------------------------------- idempotency ---

    op.add_column("deep_research_runs", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_deep_research_runs_user_id_idempotency_key",
        "deep_research_runs",
        ["user_id", "idempotency_key"],
    )
    op.add_column("council_sessions", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_council_sessions_user_id_idempotency_key",
        "council_sessions",
        ["user_id", "idempotency_key"],
    )

    # -------------------------------------------------- the run's own effort (§12.3) ---

    # Nullable, not defaulted: a run created before this column has no recorded effort, and
    # `execute` falls back to the live dial for exactly those, as it did before. A default
    # would invent an effort the run may not have been admitted at.
    op.add_column("deep_research_runs", sa.Column("reasoning_effort", sa.Text(), nullable=True))

    # ------------------------------------------- the deadline's lead (§14.1, §14.2) ---

    # Added with the preset default so every existing task carries it. Its already-scheduled
    # `next_run_at` is deliberately left where it was: recomputing a pending deadline task's
    # occurrence could move it into the past and fire it at once, so only occurrences computed
    # after this migration apply the lead (`tasks.create`, `tasks._next_for`).
    op.add_column(
        "scheduled_tasks",
        sa.Column(
            "prepare_before_minutes", sa.Integer(), server_default=sa.text("1440"), nullable=False
        ),
    )

    # ------------------------------------------------------- the ledger's purpose ---

    op.execute("ALTER TYPE model_purpose ADD VALUE IF NOT EXISTS 'deep_research_round'")


def downgrade() -> None:
    op.drop_column("scheduled_tasks", "prepare_before_minutes")
    op.drop_column("deep_research_runs", "reasoning_effort")

    op.drop_constraint(
        "uq_council_sessions_user_id_idempotency_key", "council_sessions", type_="unique"
    )
    op.drop_column("council_sessions", "idempotency_key")
    op.drop_constraint(
        "uq_deep_research_runs_user_id_idempotency_key", "deep_research_runs", type_="unique"
    )
    op.drop_column("deep_research_runs", "idempotency_key")

    # A provider request id is not a uuid ("chatcmpl-…"), so the cast is guarded: a value
    # that happens to be uuid-shaped survives, anything else becomes NULL. An unguarded
    # cast would make the rollback fail on the very rows the column exists to hold (§30.4).
    op.alter_column(
        "council_takes",
        "provider_request_id",
        existing_type=sa.Text(),
        type_=postgresql.UUID(as_uuid=True),
        existing_nullable=True,
        postgresql_using=(
            "CASE WHEN provider_request_id ~ "
            "'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' "
            "THEN provider_request_id::uuid ELSE NULL END"
        ),
    )
    op.alter_column("council_takes", "provider_request_id", new_column_name="generation_id")
    op.drop_column("council_takes", "ordinal")

    # `model_purpose`'s new value is deliberately left in place, exactly as 0007 and 0009
    # leave theirs: Postgres has no `ALTER TYPE ... DROP VALUE`, and removing it would mean
    # recreating the type against live data during a rollback, the one moment §30.4 exists
    # to keep safe. An unused enum member costs nothing.
