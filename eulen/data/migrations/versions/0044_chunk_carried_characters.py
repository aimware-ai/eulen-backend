"""Record how much of each chunk repeats the one before it: `corpus_chunks.carried_characters`

Revision ID: 0044
Revises: 0043
Created: 2026-10-19

**Expand-only** (§30.4). One column with a constant default, which Postgres adds without
rewriting the table, and one check constraint over it. The previous application version runs
unchanged against this schema: it never names the column, and every row it writes takes the
default.

**Why.** Ingestion's chunker repeats the end of each chunk at the start of the next, so that a
claim straddling the boundary is quotable from one of them (§10.12), and an attachment small
enough to inline is read back by joining its chunks in order (`chat/attachment_context.py`).
That reader used to find the repeat by comparing paragraphs, which stopped being true once the
repeat could be a closing fragment of one — every boundary read its last words twice — and
cannot be made true for source code, where `}` and `pass` recur on line after line. The
chunker knows exactly what it carried; this column keeps it (founders, 2026-10-19).

**No backfill, and that is the honest choice.** A chunk written before this migration reads as
carrying nothing, so its repeat is read twice, as before. A re-read writes the true value;
`INGESTION_VERSION` 4 asks for one, and no deployed corpus existed when this shipped.

The rollback drops the column, and its constraint with it. The value is re-derived by
re-reading.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "corpus_chunks",
        sa.Column("carried_characters", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.create_check_constraint(
        "carried_within_text",
        "corpus_chunks",
        "carried_characters >= 0 AND carried_characters <= char_length(text)",
    )


def downgrade() -> None:
    op.drop_column("corpus_chunks", "carried_characters")
