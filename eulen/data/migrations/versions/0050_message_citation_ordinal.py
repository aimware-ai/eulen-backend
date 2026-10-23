"""An ordinal on every citation, so one answer's sources have a total order

Revision ID: 0050
Revises: 0049
Created: 2026-10-24

**Expand-only** (§30.4). One column with a server default; the previous application version
never reads it and every insert it makes is covered by the default.

**Why it is needed.** A citation set was ordered by `created_at`, and `now()` is the
*transaction* instant: every citation of one answer shares it exactly, so the order was
whatever the planner returned — and the only remaining tie-break was `id`, a random uuid.
Two spans quoting the same passage (two ingested copies of one paper) were therefore
attributed in an arbitrary order, and a reader that hands one row to each `[n]` marker by
position — an export, or the sources list beneath the answer — could name the wrong source.
`ordinal` records the order the answer's markers appear in.

**Rows that already exist** are numbered by their own `(created_at, id)` order, which is the
same order the reads fell back on before this revision: no stored answer changes which
source it names first. Every row written afterwards carries its writer's own number.

The rollback drops the column; no citation is removed either way.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0050"
down_revision: str | None = "0049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "message_citations",
        sa.Column("ordinal", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.execute(
        """
        UPDATE message_citations
        SET ordinal = numbered.ordinal
        FROM (
            SELECT id,
                   row_number() OVER (PARTITION BY message_id ORDER BY created_at, id) - 1
                   AS ordinal
            FROM message_citations
        ) AS numbered
        WHERE message_citations.id = numbered.id
        """
    )


def downgrade() -> None:
    op.drop_column("message_citations", "ordinal")
