"""Visual page embeddings — §33.1 item 5's confirmed `visual+text` ranking signal

Revision ID: 0013
Revises: 0012
Created: 2026-09-17

**Renumbered 0012 -> 0013 during reconciliation with `origin/main` (2026-09-18).** Written
and originally numbered 0012 against local main before `0012_web_search_provider_rate_limited`
landed on `origin/main` first — same predecessor (0011), independently authored, no relation
between the two changes. Chained after it here rather than the reverse only because that one
reached `origin/main` first; nothing about either migration's content depends on the order,
and both are expand-only.

**One new table, expand-only** (§30.4). `corpus_page_embeddings` holds one vector per
`(document_id, page, model)` from `nvidia/llama-nemotron-embed-vl-1b-v2` — the page image
and that page's own extracted text, embedded together, which is the `visual+text`
formulation `eval/pixel/confirmatory-v1/PREREGISTRATION.md` confirmed on an independent
26-document corpus after `eval/pixel/books-v1/report.json` first found it on the discovery
corpus. Nothing existing is altered: the previous application version runs unchanged against
this schema, and a rollback needs no down-migration against live data.

**`halfvec(2048)`, not `vector(2048)`.** The model's native output is 2048-dimensional,
confirmed against real API responses from both runs rather than assumed from documentation,
and neither run requested `dimensions` truncation — so production stores exactly what was
measured. `vector`'s HNSW index is capped at 2000 dimensions (§32.14); pgvector 0.8.1's
`halfvec` type indexes with HNSW up to 4000, verified against the deployed extension
(`SELECT extversion FROM pg_extension WHERE extname='vector'` returned `0.8.1` on
2026-09-17, and a scratch `CREATE INDEX ... USING hnsw (v halfvec_cosine_ops)` on a
`halfvec(2048)` column succeeded against the same instance this migration targets).

**Page-keyed, not chunk-keyed** (`eulen/knowledge/models.py`'s `CorpusPageEmbedding`
docstring has the full reasoning). A page commonly holds several `corpus_chunks` rows; this
table holds one vector per page, and retrieval resolves a ranked page down to its real,
citation-ready chunks by an equality join on `(document_id, page)` rather than by a second
addressing scheme.

**`role` is a closed enum with one member today** (`page_embedding_role`). The confirmatory
run also measured `text`, `visual` alone, `fusion` and `fusion+text`; only `visual_text` is
what production ingests, and the column exists so a later formulation is a new row rather
than a silent redefinition of what an existing one means.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import HALFVEC
from sqlalchemy.dialects import postgresql

VISUAL_EMBEDDING_DIMENSIONS = 2048
"""The dimensionality of `corpus_page_embeddings.embedding` (§10.4's `vector(N)` convention,
applied here to `halfvec`).

**Written out rather than imported from `eulen/knowledge/models.py`, deliberately** — the
same rule every earlier migration follows for `EMBEDDING_DIMENSIONS`. A migration describes
the schema as it was on the day it ran, and importing an application constant would let a
future edit silently change what an old migration means.

`tests/eulen/data/test_migrations.py` asserts this agrees with
`eulen.knowledge.models.VISUAL_EMBEDDING_DIMENSIONS`, so a change to one without the other
fails rather than drifting.
"""

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PAGE_EMBEDDING_ROLE = postgresql.ENUM("visual_text", name="page_embedding_role", create_type=False)


def upgrade() -> None:
    bind = op.get_bind()
    PAGE_EMBEDDING_ROLE.create(bind, checkfirst=False)

    op.create_table(
        "corpus_page_embeddings",
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("role", PAGE_EMBEDDING_ROLE, nullable=False),
        sa.Column("embedding", HALFVEC(VISUAL_EMBEDDING_DIMENSIONS), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_corpus_page_embeddings_document_id_corpus_documents",
        ),
        sa.PrimaryKeyConstraint("document_id", "page", "model", name="pk_corpus_page_embeddings"),
    )
    op.create_index(
        "ix_corpus_page_embeddings_embedding",
        "corpus_page_embeddings",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "halfvec_cosine_ops"},
    )


def downgrade() -> None:
    op.drop_index("ix_corpus_page_embeddings_embedding", table_name="corpus_page_embeddings")
    op.drop_table("corpus_page_embeddings")

    bind = op.get_bind()
    PAGE_EMBEDDING_ROLE.drop(bind, checkfirst=False)
