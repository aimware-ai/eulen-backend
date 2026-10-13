"""Record how a reference-manager sync ended: `reference_manager_connections.last_status`
and its companions

Revision ID: 0026
Revises: 0025
Created: 2026-10-13

**Expand-only** (§30.4). One new enum type and five nullable columns; the previous application
version never reads them and every insert it makes is covered by the null default.

**Why.** A reference-manager sync runs on a worker, so its outcome was a log line and nothing
else. An import that stopped at `reference_manager_import_max_entries` looked exactly like one
that found nothing new, and a sync that failed on an expired Mendeley token looked like one
that had simply not run — the student could see neither. These columns are what
`GET /v1/reference-managers` reads: the status (`ok`/`truncated`/`failed`), what was imported
and skipped, when, and a closed-set reason for a failure.

The rollback drops the columns and the type; the outcomes are lost, and the next sync writes
them again.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SYNC_STATUS = postgresql.ENUM(
    "ok", "truncated", "failed", name="reference_sync_status", create_type=False
)


def upgrade() -> None:
    SYNC_STATUS.create(op.get_bind(), checkfirst=True)
    op.add_column(
        "reference_manager_connections",
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "reference_manager_connections",
        sa.Column("last_status", SYNC_STATUS, nullable=True),
    )
    op.add_column(
        "reference_manager_connections", sa.Column("last_imported", sa.Integer(), nullable=True)
    )
    op.add_column(
        "reference_manager_connections", sa.Column("last_skipped", sa.Integer(), nullable=True)
    )
    op.add_column(
        "reference_manager_connections", sa.Column("last_error", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("reference_manager_connections", "last_error")
    op.drop_column("reference_manager_connections", "last_skipped")
    op.drop_column("reference_manager_connections", "last_imported")
    op.drop_column("reference_manager_connections", "last_status")
    op.drop_column("reference_manager_connections", "last_synced_at")
    postgresql.ENUM(name="reference_sync_status").drop(op.get_bind(), checkfirst=True)
