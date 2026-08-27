"""Retrieval, grounding and the citation guarantee

Revision ID: 0006
Revises: 0005
Created: 2026-08-27

§4.2's `knowledge` domain as far as Phase 7 owns it, plus the two columns the conversation
domain gains from it: `messages.detected_language` (§7.8, written by §10.2's router) and
`message_citations` (§10.12).

**Creation order is a dependency order.** `corpus_documents` before `corpus_chunks` (which
references it), chunks before `corpus_chunk_embeddings` and before `message_citations`
(which reference them), and `retrieval_events` after `generations`, which migration 0005
created.

**`(document_id, page, bbox)` is here from the first migration that creates the table**
(§10.4, §32.38). `EULEN_UX_BLUEPRINT.md` §6.2 promises the passage rather than the title,
and that promise depends on the parse stage emitting coordinates — adding the columns after
ingestion means re-ingesting the entire corpus. The check constraint pairs them: a bbox
without a page addresses nothing, and a page whose rectangle was lost cannot satisfy
§10.12's second verification.

**`corpus_documents.licence_cleared_at` is nullable and the retrieval query filters on it
unconditionally** (§10.3.1). §4.3.2's sourcing principle is enforced in the schema rather
than by process discipline: an uncleared document can be ingested and indexed for internal
evaluation and can never be returned to a student. §29.2's licence-gate test holds that
against the query.

**Two indexes here are the retrieval layer's whole performance story**, and both are
created with the table rather than added later:

- **GIN over `corpus_chunks.search_vector`** — §10.5's lexical arm. Computing
  `to_tsvector` per query instead would be a sequential scan of the corpus on every
  grounded turn.
- **HNSW over `corpus_chunk_embeddings.embedding` with `vector_cosine_ops`** — §10.5's
  vector arm. The operator class is part of the index: a query using a different distance
  falls back to a sequential scan while looking like it is using it. HNSW is possible at
  all only because §32.14 caps the dimension at 2000, and 1024 is comfortably inside it.

**`corpus_chunk_embeddings` is keyed by `(chunk_id, model)`, not by a surrogate** (§32.14).
Two vectors of the same dimension from two models are not interchangeable, so a
re-embedding run writes the new model's rows *alongside* the old model's rather than after
them — which is what makes an embedding-model change a bulk job rather than an outage.

**`retrieval_events.source` is text, not a native enum** (§10.1.1). The hierarchy is
required to be configuration rather than control flow — "adding one when a contract lands,
or removing one when it lapses, is a configuration change" — and a native enum would put an
`ALTER TYPE` on the path of that change.

Expand-migrate-contract (§30.4): this migration creates tables and adds three nullable or
defaulted columns, so it is backward-compatible with the application version that precedes
it — an older process ignores the new columns and the new tables, and the `NOT NULL`
columns it adds all carry server defaults.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

EMBEDDING_DIMENSIONS = 1024
"""The dimensionality of `corpus_chunk_embeddings.embedding` (§10.4's `vector(N)`, §32.14).

**Written out rather than imported from `eulen/knowledge/models.py`, deliberately** — the
same rule migration 0005 states for `user_memories.embedding`. A migration describes the
schema as it was on the day it ran, and importing an application constant would let a
future edit silently change what an old migration means. It is also what keeps `eulen/data/`
free of any functional-area import (§1's one-way dependency rule).

`tests/eulen/data/test_migrations.py` asserts the two agree, so a change to one without the
other fails rather than drifting.
"""

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DOCUMENT_KIND = postgresql.ENUM(
    "book", "user_upload", "paper", "web", name="document_kind", create_type=False
)
CAPABILITY_STATE = postgresql.ENUM(
    "ok", "empty", "absent", "error", "not_checked", name="capability_state", create_type=False
)
"""§10.11's four-plus-one states, in full.

A native enum here and text for `retrieval_events.source` beside it, and the asymmetry is
the point: which *sources* exist is configuration that changes with a contract (§10.1.1),
while what a source may *say* is architecture — §32.44 fixes exactly five states, and a
sixth would be a decision, not a deployment.
"""

NOT_CHECKED_REASON = postgresql.ENUM(
    "router_did_not_select",
    "source_unavailable",
    "rung_ceiling_reached",
    "budget_exhausted",
    "satisfied_higher",
    "scope_excluded",
    "not_entitled",
    name="not_checked_reason",
    create_type=False,
)
"""Why a rung was skipped (§10.1.1 requirement 3).

Seven values, closed, because the question this column answers is a `GROUP BY`: which rung
stopped being consulted, and starting when. Free text would make that query a string match
against whatever each phase happened to write.
"""

_TYPES = (DOCUMENT_KIND, CAPABILITY_STATE, NOT_CHECKED_REASON)


def upgrade() -> None:
    bind = op.get_bind()
    for enum_type in _TYPES:
        enum_type.create(bind, checkfirst=False)

    op.create_table(
        "corpus_documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", DOCUMENT_KIND, nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("university_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("major_id", postgresql.UUID(as_uuid=True), nullable=True),
        # §10.3.1: null until clearance is recorded, and the retrieval query filters on it
        # unconditionally.
        sa.Column("licence_cleared_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("born_digital", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("parse_engine", sa.Text(), nullable=True),
        sa.Column("parse_confidence", sa.Float(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["university_id"],
            ["universities.id"],
            name="fk_corpus_documents_university_id_universities",
        ),
        sa.ForeignKeyConstraint(
            ["major_id"], ["majors.id"], name="fk_corpus_documents_major_id_majors"
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_corpus_documents_owner_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_corpus_documents"),
    )
    op.create_index(
        "ix_corpus_documents_kind_university_id_major_id",
        "corpus_documents",
        ["kind", "university_id", "major_id"],
    )
    op.create_index("ix_corpus_documents_owner_user_id", "corpus_documents", ["owner_user_id"])

    op.create_table(
        "corpus_chunks",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page", sa.Integer(), nullable=True),
        sa.Column("bbox", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("order_index", sa.Integer(), nullable=False),
        sa.Column(
            "quality_flags",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("search_vector", postgresql.TSVECTOR(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_chunks_document_id_corpus_documents",
        ),
        # §10.4: a bbox without a page addresses nothing, and a page whose rectangle was
        # lost cannot satisfy §10.12's page-span check.
        sa.CheckConstraint("(page IS NULL) = (bbox IS NULL)", name="page_and_bbox_together"),
        sa.PrimaryKeyConstraint("id", name="pk_corpus_chunks"),
    )
    op.create_index(
        "ix_corpus_chunks_document_id_order_index",
        "corpus_chunks",
        ["document_id", "order_index"],
    )
    op.create_index(
        "ix_corpus_chunks_search_vector",
        "corpus_chunks",
        ["search_vector"],
        postgresql_using="gin",
    )

    op.create_table(
        "corpus_chunk_embeddings",
        sa.Column("chunk_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(EMBEDDING_DIMENSIONS), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["chunk_id"],
            ["corpus_chunks.id"],
            name="fk_corpus_chunk_embeddings_chunk_id_corpus_chunks",
        ),
        sa.PrimaryKeyConstraint("chunk_id", "model", name="pk_corpus_chunk_embeddings"),
    )
    op.create_index(
        "ix_corpus_chunk_embeddings_embedding",
        "corpus_chunk_embeddings",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )

    op.create_table(
        "retrieval_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("generation_id", postgresql.UUID(as_uuid=True), nullable=False),
        # Text rather than a native enum: §10.1.1 makes the hierarchy configuration.
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("rung", sa.Integer(), nullable=False),
        sa.Column("state", CAPABILITY_STATE, nullable=False),
        sa.Column("not_checked_reason", NOT_CHECKED_REASON, nullable=True),
        sa.Column("latency_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("result_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["generation_id"],
            ["generations.id"],
            name="fk_retrieval_events_generation_id_generations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_retrieval_events"),
    )
    op.create_index("ix_retrieval_events_generation_id", "retrieval_events", ["generation_id"])
    op.create_index(
        "ix_retrieval_events_source_created_at", "retrieval_events", ["source", "created_at"]
    )

    op.create_table(
        "message_citations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("char_start", sa.Integer(), nullable=False),
        sa.Column("char_end", sa.Integer(), nullable=False),
        sa.Column("page", sa.Integer(), nullable=True),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_message_citations_message_id_messages"
        ),
        sa.ForeignKeyConstraint(
            ["chunk_id"], ["corpus_chunks.id"], name="fk_message_citations_chunk_id_corpus_chunks"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_message_citations"),
    )
    op.create_index("ix_message_citations_message_id", "message_citations", ["message_id"])
    op.create_index(
        "ix_message_citations_verified_created_at",
        "message_citations",
        ["verified", "created_at"],
    )

    # §7.8: the language §10.2's router detected, feeding dialect mirroring (§22.2) and
    # language-specific retrieval (§10.5) and nothing else. Nullable, because every message
    # written before this migration has none and because classification degrades.
    op.add_column("messages", sa.Column("detected_language", sa.Text(), nullable=True))

    # §8.4's truncation record, third counter. Defaulted rather than nullable: the question
    # "how many passages did this turn have to drop" has the answer zero for every
    # generation that ran before retrieval existed, which is true rather than unknown.
    op.add_column(
        "generations",
        sa.Column("dropped_passages", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("generations", "dropped_passages")
    op.drop_column("messages", "detected_language")

    op.drop_index("ix_message_citations_verified_created_at", table_name="message_citations")
    op.drop_index("ix_message_citations_message_id", table_name="message_citations")
    op.drop_table("message_citations")

    op.drop_index("ix_retrieval_events_source_created_at", table_name="retrieval_events")
    op.drop_index("ix_retrieval_events_generation_id", table_name="retrieval_events")
    op.drop_table("retrieval_events")

    op.drop_index("ix_corpus_chunk_embeddings_embedding", table_name="corpus_chunk_embeddings")
    op.drop_table("corpus_chunk_embeddings")

    op.drop_index("ix_corpus_chunks_search_vector", table_name="corpus_chunks")
    op.drop_index("ix_corpus_chunks_document_id_order_index", table_name="corpus_chunks")
    op.drop_table("corpus_chunks")

    op.drop_index("ix_corpus_documents_owner_user_id", table_name="corpus_documents")
    op.drop_index("ix_corpus_documents_kind_university_id_major_id", table_name="corpus_documents")
    op.drop_table("corpus_documents")

    # The enum types outlive the tables whose columns used them, so a downgrade that left
    # them behind would succeed here and break the next upgrade — the run an operator does
    # under pressure. Reversed, so a type is dropped after every table that referenced it.
    bind = op.get_bind()
    for enum_type in reversed(_TYPES):
        enum_type.drop(bind, checkfirst=False)
