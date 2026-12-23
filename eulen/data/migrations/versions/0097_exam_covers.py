"""Expand: `exams.covers`

Revision ID: 0097
Revises: 0096
Created: 2026-12-23

**What an exam covers, in the person's own words**, where they said: null for every exam saved
before this, which is what "they did not say" already is.

**Expand-migrate-contract (§30.4).** A new nullable column: the previous application version neither
reads nor writes it.

**Renderable offline.** One `ALTER TABLE`.

**Rollback.** The downgrade drops the column, and what people wrote in it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0097"
down_revision: str | None = "0096"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("exams", sa.Column("covers", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("exams", "covers")
