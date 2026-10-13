"""Library removal becomes soft: `library_items.deleted_at` and `corpus_documents.deleted_at`

Revision ID: 0029
Revises: 0028
Created: 2026-10-13

**Expand-only** (§30.4). Two nullable columns and three indexes; the previous application
version never reads them, and every insert it makes is covered by the null default — which is
also the value this migration gives every existing row, i.e. "still in the Library".

**Why.** `DELETE /v1/library/items/{id}` used to purge the document's chunks and embeddings and
then delete the document row. That answered a request to stop *using* a source by destroying the
hosted-OCR bill and the embedding run that produced it, so re-adding the same file paid for both
again; and it cascaded into `document_citations` (migration 0024's `ON DELETE SET NULL`), leaving
a Writer document's citations pointing at chunks that no longer existed.

One nullable instant per table now expresses removal instead: retrieval, the Library listing and
new citations filter on it, and nothing is dropped — so an identical re-upload restores the same
rows and ids and reconnects those citations. Genuine erasure is a separate, explicit act
(`library.erase_item`).

**Two columns rather than one, deliberately.** A bookmark owns no document and is still an item a
student may remove, so the item needs its own bit; and the corpus layer must never read
`library_items` to decide what retrieval may return (§1's dependency direction), so the document
carries a copy of the same fact.

**The indexes follow `corpus_chunks.superseded_at`'s reasoning**: retrieval asks `deleted_at IS
NULL`, which nearly every row satisfies and which rides the existing indexes as a cheap filter,
so only the *removed* fraction — the small side — gets a partial index of its own. The third
index, `(user_id, sha256)`, is the identical-re-upload lookup, which is now also what decides
whether an upload restores a removed item instead of ingesting the same bytes a second time.

The rollback drops the indexes and the two columns; the rows they marked are untouched, so a
rollback simply makes every item visible again.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REMOVED_ONLY = sa.text("deleted_at IS NOT NULL")


def upgrade() -> None:
    op.add_column(
        "library_items",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "corpus_documents",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_library_items_user_id_sha256", "library_items", ["user_id", "sha256"])
    op.create_index(
        "ix_library_items_deleted_at",
        "library_items",
        ["deleted_at"],
        postgresql_where=_REMOVED_ONLY,
    )
    op.create_index(
        "ix_corpus_documents_deleted_at",
        "corpus_documents",
        ["deleted_at"],
        postgresql_where=_REMOVED_ONLY,
    )


def downgrade() -> None:
    op.drop_index("ix_corpus_documents_deleted_at", table_name="corpus_documents")
    op.drop_index("ix_library_items_deleted_at", table_name="library_items")
    op.drop_index("ix_library_items_user_id_sha256", table_name="library_items")
    op.drop_column("corpus_documents", "deleted_at")
    op.drop_column("library_items", "deleted_at")
