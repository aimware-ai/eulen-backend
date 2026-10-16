"""Make a Writer document's citation survive the source's deletion: a
`document_citations.chunk_id` foreign key that nulls on delete

Revision ID: 0029
Revises: 0028
Created: 2026-10-13

**What this fixes.** `document_citations.chunk_id` named `corpus_chunks` by string but carried
no constraint, so when a student deleted a Library item — which purges the document's chunks
(`knowledge/lifecycle.purge`) — the citation rows were left pointing at chunks that no longer
existed. Nothing read them then, but a Writer revert re-inserts citations for the restored
revision, and a dangling `chunk_id` is exactly what a later check or a future reader would
trip over.

**`ON DELETE SET NULL`, not a cascade.** A citation's *quote* is the student's own content and
must outlive the source the way `message_citations` guarantees a released answer keeps its
footnote: the row stays, the `quote`/`page` stay, and only the pointer to a now-deleted chunk
goes. §16.4's export already renders a citation whose source is gone as its quoted words
(`export/references.describe`), so this is the schema catching up to behaviour the renderer
already had.

**The repair before the constraint.** Rows already dangling are nulled first, because a foreign
key cannot be created over data that violates it. This is the one statement that rewrites live
rows, and it touches only rows that are already broken — a pointer to a chunk that does not
exist — so the previous application version (which never reads `document_citations`) runs
unchanged against the result.

The rollback drops the constraint; the nulled pointers are not restored, because the chunks
they named are gone and re-pointing at nothing would recreate the defect.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE document_citations SET chunk_id = NULL "
        "WHERE chunk_id IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM corpus_chunks WHERE corpus_chunks.id = document_citations.chunk_id)"
    )
    op.create_foreign_key(
        "fk_document_citations_chunk_id_corpus_chunks",
        "document_citations",
        "corpus_chunks",
        ["chunk_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_document_citations_chunk_id_corpus_chunks", "document_citations", type_="foreignkey"
    )
