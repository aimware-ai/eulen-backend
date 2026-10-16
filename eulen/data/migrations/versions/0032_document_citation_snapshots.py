"""A Writer citation keeps its own snapshot of the source: `document_citations.source_*`

Revision ID: 0032
Revises: 0031
Created: 2026-10-13

**Expand-only** (§30.4). Three nullable columns and one backfill; the previous application
version never reads them and every insert it makes is covered by the null default.

**Why.** Migration 0029 made a citation survive its source's deletion by nulling `chunk_id`
through the foreign key. The row and the quote stayed — but the *title* did not, so a
bibliography line for a deleted source could only print the quotation. A quotation alone is
not a bibliography entry: it names nothing a reader can look up, and §16.2's export exists to
attribute a claim to a source.

These three columns are the snapshot taken when the citation is first verified: the chunk and
document it named, and the document's title at that moment. A line whose source is gone can
then still say what the source was, marked as removed, instead of silently degrading to a
quotation — and no field is invented to fill a gap the snapshot does not cover.

**The backfill** copies each existing row's live `chunk_id` into `source_chunk_id`, which is
the identity that citation already had. Titles are not backfilled: a row whose source still
exists resolves its title live, and one whose source is already gone has no title left to
recover — it renders as a marked quotation, which is the honest answer for it.

The rollback drops the three columns.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_citations",
        sa.Column("source_chunk_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "document_citations",
        sa.Column("source_document_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column("document_citations", sa.Column("source_title", sa.Text(), nullable=True))
    op.execute(
        "UPDATE document_citations SET source_chunk_id = chunk_id WHERE chunk_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("document_citations", "source_title")
    op.drop_column("document_citations", "source_document_id")
    op.drop_column("document_citations", "source_chunk_id")
