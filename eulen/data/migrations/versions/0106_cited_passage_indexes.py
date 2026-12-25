"""Expand: the two citation tables are indexed by the passage they cite

Revision ID: 0106
Revises: 0105
Created: 2026-12-25

**`message_citations.chunk_id`** and **`document_citations.chunk_id`** are foreign keys onto
`corpus_chunks`, and neither was indexed. Deleting a passage makes Postgres look for the rows that
name it, once per passage and per table, and the retention sweep and an erased source each delete
many. Without an index every one of those looks reads the whole table.

Only the two foreign keys. `source_chunk_id`, which nothing cascades through, is read by the sweep
once per pass and stays unindexed (founder, 2026-12-25).

**Expand-only (§30.4).** Two indexes, rewriting no row; the previous version's statements stay
valid. Each table takes no writes while its index is built.

**Renderable offline.** DDL only.

**Rollback.** The downgrade drops both indexes.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0106"
down_revision: str | None = "0105"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_message_citations_chunk_id", "message_citations", ["chunk_id"])
    op.create_index("ix_document_citations_chunk_id", "document_citations", ["chunk_id"])


def downgrade() -> None:
    op.drop_index("ix_document_citations_chunk_id", table_name="document_citations")
    op.drop_index("ix_message_citations_chunk_id", table_name="message_citations")
