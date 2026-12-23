"""Expand: a document is filed under a course, and feedback on a document is kept

Revision ID: 0100
Revises: 0099
Created: 2026-12-23

**`documents.course_id`**: the catalogue course a document is for, or null (§16.2). One course, as
a card set has, where a file may be in several: a document is written for one of them.

**`document_feedback`**: one reading of a document against a set of criteria (§16.2). It names the
revision it read, so it stays true of that text however the document changes afterwards, and the
feedback it is compared with. It holds no reference to a revision Eulen wrote, because feedback
writes none.

**Expand-only (§30.4).** A nullable column, an index and a table. The previous
application version neither reads nor writes them.

**Renderable offline.** DDL only.

**Rollback.** The downgrade drops the table with every feedback in it, and the record of
which course each document was filed under. No document or revision changes.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0100"
down_revision: str | None = "0099"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("course_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_documents_course_id_courses", "documents", "courses", ["course_id"], ["id"]
    )
    op.create_index(
        "ix_documents_user_id_course_id",
        "documents",
        ["user_id", "course_id"],
        postgresql_where=sa.text("course_id IS NOT NULL"),
    )
    op.create_table(
        "document_feedback",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("instructions", sa.Text(), nullable=True),
        sa.Column("rubric_item_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rubric_title", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("compared_with_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_feedback"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_document_feedback_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["documents.id"], name="fk_document_feedback_document_id_documents"
        ),
        sa.UniqueConstraint(
            "user_id", "idempotency_key", name="uq_document_feedback_user_id_idempotency_key"
        ),
    )
    op.create_index("ix_document_feedback_user_id", "document_feedback", ["user_id"])
    op.create_index(
        "ix_document_feedback_document_id_created_at",
        "document_feedback",
        ["document_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_table("document_feedback")
    op.drop_index("ix_documents_user_id_course_id", table_name="documents")
    op.drop_constraint("fk_documents_course_id_courses", "documents", type_="foreignkey")
    op.drop_column("documents", "course_id")
