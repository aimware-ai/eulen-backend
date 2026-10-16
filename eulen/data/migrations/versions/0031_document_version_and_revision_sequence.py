"""Optimistic concurrency and a total revision order for Writer: `documents.version` and
`document_revisions.sequence`

Revision ID: 0031
Revises: 0030
Created: 2026-10-13

**Expand-only** (§30.4). Two columns with server defaults; the previous application version
never reads them and its inserts are covered by the default.

**`documents.version`.** Two devices — or two tabs — editing one document both read it, both
write it, and the second write silently discarded the first. A version counter makes that a
`409` the client can recover from ("reload, save again") instead of a lost edit nobody notices.
Every existing row starts at `1`, which is the version a client that never saw this field is
working from, so a client that sends no `If-Match` is unaffected and one that does gets the
check exactly where it matters.

**`document_revisions.sequence`.** Revisions were ordered by `created_at`, and `now()` is the
*transaction* instant: two revisions written in one transaction share it exactly, leaving the
history — and "revert to the one before this" — resolved by whichever row the planner returned
first. `sequence` is the document's `version` at the moment of the write, so the order is
total. Existing rows are numbered by their current `created_at` order, which is the best
statement available about them.

The rollback drops both columns.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )
    op.add_column(
        "document_revisions",
        sa.Column("sequence", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    # Number the rows that already exist by their own `created_at` order — the only ordering
    # statement the schema ever had about them — then drop the temporary default.
    op.execute(
        "UPDATE document_revisions r SET sequence = s.ordinal FROM ("
        "SELECT id, row_number() OVER (PARTITION BY document_id ORDER BY created_at, id) "
        "AS ordinal FROM document_revisions) s WHERE r.id = s.id"
    )
    op.alter_column("document_revisions", "sequence", server_default=None)


def downgrade() -> None:
    op.drop_column("document_revisions", "sequence")
    op.drop_column("documents", "version")
