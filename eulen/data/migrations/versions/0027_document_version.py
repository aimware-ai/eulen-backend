"""Optimistic concurrency for Writer: `documents.version`

Revision ID: 0027
Revises: 0026
Created: 2026-10-13

**Expand-only** (§30.4). One column with a server default; the previous application version
never reads it and its inserts are covered by the default.

**Why.** Two devices — or two tabs — editing one document both read it, both write it, and
the second write silently discarded the first. A version counter makes that a `409` the
client can recover from ("reload, save again") instead of a lost edit nobody notices.

Every existing row starts at `1`, which is the version a client that never saw this field is
working from — so a client that sends no `If-Match` is unaffected, and one that does gets the
check exactly where it matters. The rollback drops the column.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("documents", "version")
