"""Expand: Writer drafts as proposals, and a revision history that says what it restored

Revision ID: 0077
Revises: 0076
Created: 2026-12-10

Frontend-driven enhancements (2026-12-10; `eulen-frontend` `docs/design/31-writer-architecture.md`):

- **`document_edit_requests.proposed_content`** (JSONB) and **`base_version`** (integer). A draft
  may now be asked for as a *proposal*: the assistant's answer passes every gate a write would,
  and is kept here — the whole content the document would hold, and the document version it was
  made against — instead of being written into the document. The student then accepts it, in
  whole or in part, or discards it (§16.2: Eulen drafts *with* the student, never a silent
  replacement).
- **`edit_request_status` gains `proposed` and `discarded`**: a proposal waiting for the student,
  and one they declined.
- **`document_revisions.restored_from_revision_id`** (uuid): for a revert, the revision whose
  content it restored. Not a foreign key, for the reason `generation_id` is not one.

**Expand-only** (§30.4). Nullable columns and two new enum members: no existing row holds any of
them and the previous application version neither reads nor writes them, so it runs unchanged
against this schema. Nothing is backfilled — a revert written before this revision did not record
what it restored, and inventing it from content equality would be a guess.

**The `ADD VALUE` statements are last**, so nothing after them in this transaction could use a
value the transaction has not yet committed — the order 0041 keeps.

**Renderable offline.** DDL only; `alembic upgrade --sql` shows it.

**Rollback.** The downgrade drops the three columns: open proposals and the record of what each
revert restored are lost, and every document, revision and applied request is untouched. The two
enum members stay on `edit_request_status` — Postgres has no `ALTER TYPE ... DROP VALUE`, and
recreating the type would rewrite every row that uses it (0036's note). A row left `proposed` or
`discarded` by a rollback reads to the previous release as a status it does not know, so roll back
only after `UPDATE document_edit_requests SET status = 'refused', error_reason = 'withdrawn'
WHERE status IN ('proposed', 'discarded')` — the same "asked, and nothing was written" a refusal
already records.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0077"
down_revision: str | None = "0076"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_edit_requests",
        sa.Column("proposed_content", postgresql.JSONB(), nullable=True),
    )
    op.add_column("document_edit_requests", sa.Column("base_version", sa.Integer(), nullable=True))
    op.add_column(
        "document_revisions",
        sa.Column("restored_from_revision_id", postgresql.UUID(as_uuid=True), nullable=True),
    )

    op.execute("ALTER TYPE edit_request_status ADD VALUE IF NOT EXISTS 'proposed'")
    op.execute("ALTER TYPE edit_request_status ADD VALUE IF NOT EXISTS 'discarded'")


def downgrade() -> None:
    op.drop_column("document_revisions", "restored_from_revision_id")
    op.drop_column("document_edit_requests", "base_version")
    op.drop_column("document_edit_requests", "proposed_content")
    # `proposed` and `discarded` are left on `edit_request_status`: see this migration's docstring.
