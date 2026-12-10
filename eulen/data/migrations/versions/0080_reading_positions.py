"""Expand: `reading_positions`

Revision ID: 0080
Revises: 0077
Created: 2026-12-10

Frontend-driven enhancement (2026-12-10), so a student's place in their own file follows them
from one device to the next (§16.1, `eulen/workspace/reading.py`). One row per student per file:
the file's corpus document (`document_id`, which is the Library upload's or the attachment's own
id), the page they were on, when they were on it (`read_at`) and when the row was last written
(`updated_at`). Keyed on `(document_id, user_id)` — the student's one place in that file — with
§4.2's index on `user_id` beside it; `page` is checked to be at least 1.

**Nothing is backfilled.** No position was ever stored before this revision, so there is none to
carry over: every file reads as never opened until its reader saves a place.

**Expand-migrate-contract (§30.4).** A new table: the previous application version neither reads
nor writes it.

**Renderable offline.** One `CREATE TABLE` and one index; `alembic upgrade --sql` shows both.

**Rollback.** The downgrade drops the table. Every stored position is lost and each file opens at
its first page, as before this revision; nothing else is touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0080"
down_revision: str | None = "0077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reading_positions",
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("document_id", "user_id", name="pk_reading_positions"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_reading_positions_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_reading_positions_document_id_corpus_documents",
        ),
        sa.CheckConstraint("page >= 1", name="page_is_positive"),
    )
    op.create_index("ix_reading_positions_user_id", "reading_positions", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_reading_positions_user_id", table_name="reading_positions")
    op.drop_table("reading_positions")
