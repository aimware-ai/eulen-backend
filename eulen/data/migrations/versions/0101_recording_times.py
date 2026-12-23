"""Keep when a recording reaches each part of its transcript: `corpus_chunks.starts_at_seconds`

Revision ID: 0101
Revises: 0100
Created: 2026-12-23

**Expand-only** (§30.4). One nullable column, which Postgres adds without rewriting the table, and
one check over it. The previous application version runs unchanged against this schema: it never
names the column, and every row it writes leaves it null.

**No backfill.** A recording transcribed before this has no times to read back, and transcribing it
again would be charged. It keeps its transcript and its citations, without times.

The rollback drops the column and its constraint, and with them the times: only transcribing a
recording again would bring them back.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0101"
down_revision: str | None = "0100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("corpus_chunks", sa.Column("starts_at_seconds", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "starts_at_seconds_not_negative", "corpus_chunks", "starts_at_seconds >= 0"
    )


def downgrade() -> None:
    op.drop_column("corpus_chunks", "starts_at_seconds")
