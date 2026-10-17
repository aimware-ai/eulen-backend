"""Record why a provider's call ended: `generations.finish_reason`

Revision ID: 0038
Revises: 0037
Created: 2026-10-16

**Expand-only** (§30.4). One nullable column; nothing is written, rewritten or backfilled, and
the previous application version runs unchanged against this schema — it never reads the column
and every insert it makes leaves it null.

**Why not backfill.** A released row cannot be classified: a generation that ended because the
model stopped and one that ended because it reached the output bound are indistinguishable in
the row, and output tokens do not separate them — a truncated turn can be short, because
reasoning counts against the same bound. Reading `usage_output_tokens` against the effort-
derived cap would manufacture a fact for every historical row that the provider never reported,
which is the same reasoning `0037_unaccounted_credits` records for leaving its own column null.

**What reads it.** `chat.streaming.EventKind.TRUNCATED` is derived from it on the live turn, so
a student reading an answer that stopped mid-sentence is told why rather than left to infer it
from a pause; and a query over this column is what makes the frequency of truncation answerable
after the fact, which the recorded evaluation runs could not answer at all because the field was
never persisted (`dossier/deepseek-harness.md` §3.1, U7).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Text rather than an enum, matching `reasoning_effort` on the same table: the value is
    # the provider's own vocabulary as of the day the call was made, and a native enum would
    # make the next correction to it a migration over rows that were right when written.
    op.add_column("generations", sa.Column("finish_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("generations", "finish_reason")
