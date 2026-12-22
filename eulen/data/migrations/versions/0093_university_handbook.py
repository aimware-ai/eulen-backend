"""Expand: what a university publishes about being there

Revision ID: 0093
Revises: 0092
Created: 2026-12-22

**The catalogue** (§8.3.2, §32.133). `universities.handbook` holds the rules, academic dates,
systems and services each university publishes, every one with its official source
(`accounts.handbook.Handbook`). The release's catalogue sync fills it in the same deploy.

**Expand-only** (§30.4). Nullable, and a release that does not know it ignores it.

**Renderable offline.** DDL only.

**Rollback.** The downgrade drops the column. The bundled files still hold everything in it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0093"
down_revision: str | None = "0092"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "universities",
        sa.Column("handbook", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("universities", "handbook")
