"""Data-layer foundation: pgvector, and the due-work table

Revision ID: 0001
Revises:
Created: 2026-08-22

The first migration, and the one that establishes what every later migration may assume:
a PostgreSQL database with `pgvector` available, and nothing else.

**`CREATE EXTENSION IF NOT EXISTS vector` is here rather than assumed** because §32.67's
portability claim is that the same migrations run against Supabase Postgres, Railway
Postgres, or any managed Postgres offering pgvector. A managed host that pre-installs
the extension makes this a no-op; a plain Postgres image needs it, and if the migration
did not create it the claim would hold only against hosts that had already done the work.
`IF NOT EXISTS` is what makes it safe on both.

This is also the boundary being tested: `vector` and `plpgsql` are the only extensions
this schema will ever require. No `pg_net`, no vendor extension, no database function
standing in for application logic, no RLS (§4.1, §32.21, §32.67).

Expand-migrate-contract (§30.4): this migration only creates, so it is trivially
backward-compatible with the application version that precedes it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "due_work",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_by", sa.Text(), nullable=True),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_due_work")),
        sa.UniqueConstraint("kind", "reference", name=op.f("uq_due_work_kind_reference")),
    )
    op.create_index(op.f("ix_due_work_next_run_at"), "due_work", ["next_run_at"], unique=False)
    op.create_index(op.f("ix_due_work_owner_user_id"), "due_work", ["owner_user_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_due_work_owner_user_id"), table_name="due_work")
    op.drop_index(op.f("ix_due_work_next_run_at"), table_name="due_work")
    op.drop_table("due_work")

    # The extension is deliberately left installed. Dropping it would cascade to every
    # `vector` column in the database, which on a rollback is the one outcome a rollback
    # exists to avoid; and an extension nothing references costs nothing to leave.
