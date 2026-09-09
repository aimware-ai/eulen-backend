"""Workspace — Library, Writer, artifacts & export

Revision ID: 0010
Revises: 0009
Created: 2026-09-05

Phase 11's nine tables (§16.1–§16.4): `library_items`, `reference_import_records`,
`reference_manager_connections`, `documents`, `document_revisions`, `document_citations`,
`card_sets`, `cards`, `exports`.

**`reference_import_records`, deliberately not `source_records`.** `eulen/knowledge/
external/models.py` already owns a `source_records` table from migration 0007 — a shared,
DOI-keyed cache of credibility and retraction signals, global across every student. This
phase's reference-manager import needs the opposite shape: one student's own imported
bibliographic entry. Same English word, two different tables and two different names.

**`library_items.bookmarked_document_id` is the one foreign key into another domain's
table**, referencing `corpus_documents` (migration 0006). Safe at creation time because the
document a bookmark names already exists by the time it is bookmarked — unlike `library_
items.id` itself, which aliases a `corpus_documents.id` that may not exist yet for a
pending upload, and therefore carries no constraint (§16.1, `eulen/chat/attachments.py`
carries the same asymmetry for the same reason).

**Expand-migrate-contract throughout** (§30.4): every table here is additive, and nothing
in Phase 11 alters a column an earlier phase's process reads.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# ------------------------------------------------------------------------- enums ---
#
# Declared explicitly and created with `checkfirst=False` before any table that uses
# them, following 0002-0009: an inline `sa.Enum(...)` emits `CREATE TYPE` on every use,
# which is invisible until the second column that needs the same type fails.

LIBRARY_ITEM_KIND = postgresql.ENUM(
    "upload",
    "pinned_passage",
    "reference_import",
    "bookmark",
    name="library_item_kind",
    create_type=False,
)
LIBRARY_INGEST_STATUS = postgresql.ENUM(
    "pending",
    "processing",
    "ready",
    "failed",
    name="library_ingest_status",
    create_type=False,
)
REFERENCE_MANAGER_VENDOR = postgresql.ENUM(
    "zotero",
    "mendeley",
    "endnote",
    name="reference_manager_vendor",
    create_type=False,
)
EDITOR_KIND = postgresql.ENUM("doc", "sheet", "slides", name="editor_kind", create_type=False)
REVISION_ORIGIN = postgresql.ENUM("user", "assistant", name="revision_origin", create_type=False)
CARD_SET_KIND = postgresql.ENUM("flashcards", "quiz", name="card_set_kind", create_type=False)
CARD_SET_CREATOR = postgresql.ENUM(
    "user",
    "skill",
    "agent_task",
    name="card_set_creator",
    create_type=False,
)
CARD_KIND = postgresql.ENUM(
    "flashcard",
    "multiple_choice",
    "short_answer",
    name="card_kind",
    create_type=False,
)
EXPORT_SUBJECT_KIND = postgresql.ENUM(
    "document",
    "library_item",
    "card_set",
    "message",
    "council_session",
    name="export_subject_kind",
    create_type=False,
)
EXPORT_FORMAT = postgresql.ENUM(
    "docx",
    "pdf",
    "xlsx",
    "pptx",
    "csv",
    "bibtex",
    "ris",
    name="export_format",
    create_type=False,
)
EXPORT_STATUS = postgresql.ENUM(
    "pending",
    "processing",
    "ready",
    "failed",
    name="export_status",
    create_type=False,
)

_ALL_ENUMS: tuple[postgresql.ENUM, ...] = (
    LIBRARY_ITEM_KIND,
    LIBRARY_INGEST_STATUS,
    REFERENCE_MANAGER_VENDOR,
    EDITOR_KIND,
    REVISION_ORIGIN,
    CARD_SET_KIND,
    CARD_SET_CREATOR,
    CARD_KIND,
    EXPORT_SUBJECT_KIND,
    EXPORT_FORMAT,
    EXPORT_STATUS,
)


def upgrade() -> None:
    bind = op.get_bind()
    for enum in _ALL_ENUMS:
        enum.create(bind, checkfirst=False)

    # ------------------------------------------------------------ reference import ---
    # Created before `library_items`, which foreign-keys into it.

    op.create_table(
        "reference_import_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("vendor", REFERENCE_MANAGER_VENDOR, nullable=False),
        sa.Column("vendor_item_id", sa.Text(), nullable=True),
        sa.Column("doi", sa.Text(), nullable=True),
        sa.Column("normalised_title", sa.Text(), nullable=False),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("authors", postgresql.JSONB(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("venue", sa.Text(), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("item_type", sa.Text(), nullable=True),
        sa.Column(
            "raw_metadata", postgresql.JSONB(), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_reference_import_records_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_reference_import_records"),
    )
    op.create_index("ix_reference_import_records_user_id", "reference_import_records", ["user_id"])
    op.create_index(
        "ix_reference_import_records_user_id_doi", "reference_import_records", ["user_id", "doi"]
    )
    op.create_index(
        "ix_reference_import_records_user_id_normalised_title_year",
        "reference_import_records",
        ["user_id", "normalised_title", "year"],
    )

    op.create_table(
        "reference_manager_connections",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("vendor", REFERENCE_MANAGER_VENDOR, nullable=False),
        sa.Column("access_token", sa.Text(), nullable=False),
        sa.Column("access_token_secret", sa.Text(), nullable=True),
        sa.Column("refresh_token", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("external_account_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_reference_manager_connections_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_reference_manager_connections"),
        sa.UniqueConstraint(
            "user_id", "vendor", name="uq_reference_manager_connections_user_vendor"
        ),
    )
    op.create_index(
        "ix_reference_manager_connections_user_id", "reference_manager_connections", ["user_id"]
    )

    # --------------------------------------------------------------------- Library ---

    op.create_table(
        "library_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", LIBRARY_ITEM_KIND, nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column(
            "tags", postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("source_document_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_chunk_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("bookmarked_document_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_record_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("mime", sa.Text(), nullable=True),
        sa.Column("bytes", sa.Integer(), nullable=True),
        sa.Column("sha256", sa.Text(), nullable=True),
        sa.Column("storage_key", sa.Text(), nullable=True),
        sa.Column("ingest_status", LIBRARY_INGEST_STATUS, nullable=True),
        sa.Column("ingest_engine", sa.Text(), nullable=True),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("error_reason", sa.Text(), nullable=True),
        sa.Column("ingested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_library_items_user_id_users"),
        sa.ForeignKeyConstraint(
            ["bookmarked_document_id"],
            ["corpus_documents.id"],
            name="fk_library_items_bookmarked_document_id_corpus_documents",
        ),
        sa.ForeignKeyConstraint(
            ["source_record_id"],
            ["reference_import_records.id"],
            name="fk_library_items_source_record_id_reference_import_records",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_library_items"),
        sa.UniqueConstraint("source_record_id", name="uq_library_items_source_record_id"),
    )
    op.create_index("ix_library_items_user_id", "library_items", ["user_id"])
    op.create_index(
        "ix_library_items_user_id_created_at", "library_items", ["user_id", "created_at"]
    )
    op.create_index("ix_library_items_tags", "library_items", ["tags"], postgresql_using="gin")

    # ---------------------------------------------------------------------- Writer ---

    op.create_table(
        "documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", EDITOR_KIND, nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_documents_user_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_documents"),
    )
    op.create_index("ix_documents_user_id", "documents", ["user_id"])
    op.create_index("ix_documents_user_id_updated_at", "documents", ["user_id", "updated_at"])

    op.create_table(
        "document_revisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("origin", REVISION_ORIGIN, nullable=False),
        sa.Column("generation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["documents.id"], name="fk_document_revisions_document_id_documents"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_revisions"),
    )
    op.create_index(
        "ix_document_revisions_document_id_created_at",
        "document_revisions",
        ["document_id", "created_at"],
    )

    op.create_table(
        "document_citations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("page", sa.Integer(), nullable=True),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["documents.id"], name="fk_document_citations_document_id_documents"
        ),
        sa.ForeignKeyConstraint(
            ["revision_id"],
            ["document_revisions.id"],
            name="fk_document_citations_revision_id_document_revisions",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_citations"),
    )
    op.create_index("ix_document_citations_revision_id", "document_citations", ["revision_id"])

    # ------------------------------------------------------- Flashcards and quizzes ---

    op.create_table(
        "card_sets",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("kind", CARD_SET_KIND, nullable=False),
        sa.Column("created_by", CARD_SET_CREATOR, nullable=False),
        sa.Column("source_task_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_skill_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_card_sets_user_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_card_sets"),
    )
    op.create_index("ix_card_sets_user_id", "card_sets", ["user_id"])
    op.create_index("ix_card_sets_user_id_created_at", "card_sets", ["user_id", "created_at"])

    op.create_table(
        "cards",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("card_set_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_index", sa.Integer(), nullable=False),
        sa.Column("kind", CARD_KIND, nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("choices", postgresql.JSONB(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["card_set_id"], ["card_sets.id"], name="fk_cards_card_set_id_card_sets"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_cards"),
    )
    op.create_index("ix_cards_card_set_id_order_index", "cards", ["card_set_id", "order_index"])

    # ---------------------------------------------------------------------- Export ---

    op.create_table(
        "exports",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject_kind", EXPORT_SUBJECT_KIND, nullable=False),
        sa.Column("subject_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("format", EXPORT_FORMAT, nullable=False),
        sa.Column("status", EXPORT_STATUS, nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=True),
        sa.Column("error_reason", sa.Text(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_exports_user_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_exports"),
    )
    op.create_index("ix_exports_user_id", "exports", ["user_id"])
    op.create_index("ix_exports_user_id_created_at", "exports", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_exports_user_id_created_at", table_name="exports")
    op.drop_index("ix_exports_user_id", table_name="exports")
    op.drop_table("exports")

    op.drop_index("ix_cards_card_set_id_order_index", table_name="cards")
    op.drop_table("cards")
    op.drop_index("ix_card_sets_user_id_created_at", table_name="card_sets")
    op.drop_index("ix_card_sets_user_id", table_name="card_sets")
    op.drop_table("card_sets")

    op.drop_index("ix_document_citations_revision_id", table_name="document_citations")
    op.drop_table("document_citations")
    op.drop_index("ix_document_revisions_document_id_created_at", table_name="document_revisions")
    op.drop_table("document_revisions")
    op.drop_index("ix_documents_user_id_updated_at", table_name="documents")
    op.drop_index("ix_documents_user_id", table_name="documents")
    op.drop_table("documents")

    op.drop_index("ix_library_items_tags", table_name="library_items")
    op.drop_index("ix_library_items_user_id_created_at", table_name="library_items")
    op.drop_index("ix_library_items_user_id", table_name="library_items")
    op.drop_table("library_items")

    op.drop_index(
        "ix_reference_manager_connections_user_id", table_name="reference_manager_connections"
    )
    op.drop_table("reference_manager_connections")

    op.drop_index(
        "ix_reference_import_records_user_id_normalised_title_year",
        table_name="reference_import_records",
    )
    op.drop_index("ix_reference_import_records_user_id_doi", table_name="reference_import_records")
    op.drop_index("ix_reference_import_records_user_id", table_name="reference_import_records")
    op.drop_table("reference_import_records")

    bind = op.get_bind()
    for enum in reversed(_ALL_ENUMS):
        enum.drop(bind, checkfirst=False)
