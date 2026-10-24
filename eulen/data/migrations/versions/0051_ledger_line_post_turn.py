"""Mark the costs a turn's retention pays for: `ledger_lines.post_turn`

Revision ID: 0051
Revises: 0050
Created: 2026-10-23

**Expand-only** (§30.4). One column with a constant default, which Postgres adds without
rewriting the table. The previous application version runs unchanged against this schema:
it never names the column, and every row it writes takes the default.

**Why a column and not the purpose.** A turn's post-turn work is the memory judge, the title
and the memory embedding, and §11.3 makes its retention pay for all three. The first two are
recognisable by purpose, but the embedding is not: a remembered fact is embedded with
`Purpose.EMBEDDING`, which an upload's chunks share, and those are charged inside their own
turn. A purpose therefore names the work while saying nothing about who pays for it, so the
classification is recorded where it is decided — `credits.charge_post_turn` — and travels
with the line.

**No backfill, and the default is the safe direction.** A line written before this migration
reads as false. Every such line was charged before any retention was measured against it, so
a false read costs nothing; a true one invented for it would claim work the retention had
already covered.

The rollback drops the column. What it held is re-derivable from the purposes for the judge
and the title, and lost for the embedding.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0051"
down_revision: str | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ledger_lines",
        sa.Column("post_turn", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("ledger_lines", "post_turn")
