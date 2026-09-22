"""Retire a chunk instead of deleting one a citation still needs

Revision ID: 0015
Revises: 0014
Created: 2026-09-21

**One nullable timestamp and one partial index, expand-only** (§30.4).

`message_citations.chunk_id` is a real foreign key onto `corpus_chunks`, because §6.2
promises "exactly where the claim came from" and a citation resolving to nothing cannot
keep that promise. Every replacement path nevertheless deleted a document's chunks
outright, so a source whose text had changed since a student cited it raised
`ForeignKeyViolationError`. On the external rung that was swallowed as "an external result
could not be materialised" and the student lost the source on every later turn, because the
body would still differ next time; on a Library removal the delete simply failed
(`eval/thinking/REPORT.md` §3.6).

`superseded_at` resolves the two guarantees rather than choosing between them. The row
stays, so the citation resolves and §10.12 still verifies the quotation against the text
that was actually quoted; `ranking.eligible()` stops returning it, so no later answer can
ground on text the document no longer contains. It is the discipline `corpus_chunks` already
states for `quality_flags` — flag rather than delete, resolve at the retrieval boundary —
applied to a chunk's lifetime instead of its quality.

**Null means current, and no backfill is needed or wanted.** Every existing chunk *is* the
current text of its document: that is precisely why deleting one was a violation. A default
of null therefore describes the existing corpus correctly rather than approximating it, and
the previous application version runs unchanged against this schema — it writes null and
reads every row, which is what it did before the column existed.

**The index is partial, and deliberately the small half.** Retrieval asks
`superseded_at IS NULL`, which will match nearly every row and is answered by the existing
`document_id`/`search_vector` indexes with a cheap filter; indexing that side would cost
writes to serve a predicate that excludes almost nothing. Retention asks the opposite —
`IS NOT NULL` and older than a horizon — and that is the scan worth an index, over a
fraction of the table. `eulen/knowledge/lifecycle.py`'s `sweep` is its only reader.

The rollback drops both. Any chunk retired while the column existed becomes current again
on downgrade, which is the honest behaviour: without the column there is nowhere to record
that it was retired, and the alternative — deleting those rows — would destroy the
citations the column was added to protect.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "corpus_chunks",
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_corpus_chunks_superseded_at",
        "corpus_chunks",
        ["superseded_at"],
        postgresql_where=sa.text("superseded_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_corpus_chunks_superseded_at", table_name="corpus_chunks")
    op.drop_column("corpus_chunks", "superseded_at")
