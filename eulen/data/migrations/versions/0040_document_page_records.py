"""Record every page of a document, independent of its chunks: `corpus_document_pages`

Revision ID: 0040
Revises: 0039
Created: 2026-10-17

**Expand-only** (§30.4). One new table; nothing is rewritten, backfilled or constrained on an
existing one. The previous application version runs unchanged against this schema: it never
reads the table, and the foreign key points from the new table at `corpus_documents`, so no
statement it issues is affected.

**Why a table of its own.** §10.3.3's discipline is flag rather than delete, and its flags live
on `corpus_chunks.quality_flags`. A page that read as nothing - a blank scan, a page OCR returned
no text for - yields no chunk, so the `sparse_page` flag meant to say so was never written and the
page was absent from every record the corpus keeps. One row per page of a paginated document, in
the same transaction as its chunks, is the record that does not depend on a chunk existing
(§32.92).

**No backfill, and that is the honest choice.** A document ingested before this migration has
no rows, which reads as *not recorded*. Reconstructing them would mean guessing which pages
produced no chunk from chunks alone, and a page that read as nothing is exactly what chunks
cannot show. A re-read (`ingestion_version`) writes them; `INGESTION_VERSION` 3 already asks for
that, and no deployed corpus existed when this shipped.

The rollback drops the table. Its rows describe a reading and are re-derived by re-reading.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "corpus_document_pages",
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column("character_count", sa.Integer(), nullable=False),
        sa.Column(
            "quality_flags",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("from_ocr", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "recovered_characters", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_document_pages_document_id_corpus_documents",
        ),
        sa.PrimaryKeyConstraint("document_id", "page", name="pk_corpus_document_pages"),
        sa.CheckConstraint("page >= 1", name="page_is_one_based"),
        sa.CheckConstraint(
            "character_count >= 0 AND recovered_characters >= 0", name="counts_are_not_negative"
        ),
    )


def downgrade() -> None:
    op.drop_table("corpus_document_pages")
