"""Close the ingestion path: page-image addresses, extracted references, an OCR checkpoint, a
pipeline version, ingestion state timestamps and a turn's attachments

Revision ID: 0023
Revises: 0022
Created: 2026-10-11

**Expand-only** (§30.4). Every statement adds; nothing rewrites a live row, and the previous
application version runs unchanged against this schema: it never reads a new column or table,
and every insert it makes is covered by a server default or a null.

- **`corpus_page_images`** — where each retained page render lives. Pages were stored under a
  content address that says nothing about the page, and the key was thrown away, so the objects
  could not be found by anything. Rows are written going forward; the objects already in the
  bucket stay unaddressed, because the document and page they belong to are not recoverable
  from a hash of their pixels. A re-ingest of a book (a pipeline-version bump, below) writes
  them.
- **`ocr_page_results`** — the checkpoint of a billed OCR engine's work, one row per page read
  (and, one step earlier, per analysis submitted), so a scanned book that fails part-way resumes
  instead of being read, and paid for, from page 1. Empty until a scan is ingested after this
  migration.
- **`corpus_document_references`** — the reference list Grobid read from a scholarly PDF, the
  data BibTeX/RIS export reads. Empty until a PDF is ingested after this migration.
- **`corpus_documents.ingestion_version`** — which pipeline produced a document. `1` on every
  existing row, which is the pipeline that produced them; a batch re-run compares it with the
  running pipeline's, so a defect fixed in the pipeline can reach documents the byte-digest skip
  would otherwise freeze.
- **`attachments.ingest_status_changed_at`** and
  **`library_items.ingest_status_changed_at`** — when the status last changed, which the
  stalled-ingestion sweeper reads. The default stamps existing rows with the migration instant,
  so a row already stuck is swept one horizon from now rather than immediately at deploy.
- **`turn_requests.attachment_ids`** — the attachments a message carries, from the request until
  the message exists (`message_attachments` is written when the turn starts). Null on every
  existing row, which is what a turn that carried none is.

The rollback drops all of it. Page-image rows and references are derivable by re-ingesting; a
stalled-row timestamp and an attachment list on a queued turn are lost, which is the state
before this migration.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "corpus_documents",
        sa.Column("ingestion_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )

    op.create_table(
        "corpus_page_images",
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_page_images_document_id_corpus_documents",
        ),
        sa.PrimaryKeyConstraint("document_id", "page", name="pk_corpus_page_images"),
    )
    op.create_index("ix_corpus_page_images_storage_key", "corpus_page_images", ["storage_key"])

    op.create_table(
        "corpus_document_references",
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("entries", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_document_references_document_id_corpus_documents",
        ),
        sa.PrimaryKeyConstraint("document_id", name="pk_corpus_document_references"),
    )

    op.create_table(
        "ocr_page_results",
        sa.Column("scope_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page_sha256", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("operation_id", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint(
            "scope_id", "page_sha256", "fingerprint", name="pk_ocr_page_results"
        ),
    )
    op.create_index("ix_ocr_page_results_updated_at", "ocr_page_results", ["updated_at"])

    for table in ("attachments", "library_items"):
        op.add_column(
            table,
            sa.Column(
                "ingest_status_changed_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    op.add_column("turn_requests", sa.Column("attachment_ids", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("turn_requests", "attachment_ids")
    for table in ("library_items", "attachments"):
        op.drop_column(table, "ingest_status_changed_at")
    op.drop_index("ix_ocr_page_results_updated_at", table_name="ocr_page_results")
    op.drop_table("ocr_page_results")
    op.drop_table("corpus_document_references")
    op.drop_index("ix_corpus_page_images_storage_key", table_name="corpus_page_images")
    op.drop_table("corpus_page_images")
    op.drop_column("corpus_documents", "ingestion_version")
