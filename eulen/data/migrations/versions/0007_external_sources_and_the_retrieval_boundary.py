"""External sources and the retrieval-side security boundary

Revision ID: 0007
Revises: 0006
Created: 2026-08-28

§4.2's two remaining `knowledge` tables — `source_records` (§10.7) and `web_cache`
(§10.10) — plus the one `users` column §10.9's toggleable rung needs.

**`source_records` exists so §32.40's retraction exclusion is a standing fact rather than
a per-turn lookup.** §10.7 excludes retracted sources from grounding *entirely* rather than
down-ranking them, because down-ranking still lets a retracted paper ground a claim. A
status read once at first encounter would keep citing a paper withdrawn afterwards, so the
row is refreshed on a schedule and the exclusion reads the row. The unique index on `doi`
is what makes that answer single-valued: two rows for one DOI would make "is this
retracted" depend on which row a query happened to read.

**`web_cache` has no `user_id`, deliberately** (§10.10). §4.2's convention puts an indexed
`user_id` on every user-scoped table; this is not one. §4.10.2 decides that scraped content
is cached and reused *across* users, and §10.10 makes the cache content-scoped so that
sharing leaks nothing — a `user_id` here would be a column no query could honestly use and
a claim about ownership that the design explicitly refuses.

**`users.web_search_enabled` defaults to `false`, and that is not a paywall.** Web search is
on every tier (`EULEN_UX_BLUEPRINT.md` §10.2); §18.2's separate quota is the differentiator,
and it already exists — migration 0003 created `web_search_quota`. What the default expresses
is that Eulen does not reach the general web until a student asks it to (§4.10.1).

**Expand-migrate-contract (§30.4).** This migration creates two tables and adds one column
carrying a server default, so it is backward-compatible with the application version that
precedes it: an older process ignores the tables it does not know about, and inserts a
`users` row without naming a column the database now fills in. No rollback needs a
down-migration against live data.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "source_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("doi", sa.Text(), nullable=True),
        sa.Column(
            "external_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        # Three-valued on purpose (§32.44's honesty applied to a credibility signal): null
        # is "not checked", which is not the same fact as "not in DOAJ".
        sa.Column("in_doaj", sa.Boolean(), nullable=True),
        # Two-valued on purpose, and the asymmetry with `in_doaj` is deliberate: the only
        # safe reading of an unknown retraction status is "not excluded", which `false`
        # already means. `fetched_at` is how recently that was true.
        sa.Column("retracted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("citation_count", sa.Integer(), nullable=True),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_source_records"),
    )
    # Unique rather than merely indexed: a DOI names one work, and §32.40's exclusion must
    # not depend on which of two rows a query read. Postgres treats NULLs as distinct, so
    # the many legitimately DOI-less sources (arXiv preprints, DOAJ articles from journals
    # that do not register) coexist under it without a partial index.
    op.create_index("uq_source_records_doi", "source_records", ["doi"], unique=True)
    # Queried by containment for the sources that have no DOI, so GIN over the document
    # rather than B-tree over one key.
    op.create_index(
        "ix_source_records_external_ids",
        "source_records",
        ["external_ids"],
        postgresql_using="gin",
    )
    # The refresh sweep reads oldest-first, so the schedule bounds staleness rather than
    # re-reading whatever it happens to select.
    op.create_index("ix_source_records_fetched_at", "source_records", ["fetched_at"])

    op.create_table(
        "web_cache",
        sa.Column("url_hash", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        # Post-§21.4-pipeline text, never raw HTML. Caching the raw page would create a
        # second route to the model that skips the choke point, which is exactly what
        # §32.60 exists to make impossible.
        sa.Column("extracted_text", sa.Text(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("firecrawl_change_status", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("url_hash", name="pk_web_cache"),
    )
    op.create_index("ix_web_cache_expires_at", "web_cache", ["expires_at"])

    op.add_column(
        "users",
        sa.Column(
            "web_search_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )

    # §10.11 keeps four different truths apart, and metering adds a fifth this phase is the
    # first to be able to reach: a rung the student is entitled to, has enabled, and cannot
    # afford this window (§18.2's separate web-search pool). Folding it into `not_entitled`
    # would tell a paying student their plan lacks something it includes.
    #
    # `ADD VALUE` is expand-only and needs no backfill, so it is backward-compatible with the
    # application version that precedes it (§30.4): an older process simply never writes the
    # new member. It is deliberately not *used* anywhere in this migration — Postgres refuses
    # a new enum value inside the transaction that added it.
    op.execute("ALTER TYPE not_checked_reason ADD VALUE IF NOT EXISTS 'quota_exhausted'")


def downgrade() -> None:
    # The `not_checked_reason` value added above is deliberately left in place. Postgres has
    # no `ALTER TYPE ... DROP VALUE`, and removing it would mean recreating the type and
    # rewriting every column that uses it — against live data, in a rollback, which is the
    # one moment §30.4 exists to keep safe. An unused enum member costs nothing.
    op.drop_column("users", "web_search_enabled")

    op.drop_index("ix_web_cache_expires_at", table_name="web_cache")
    op.drop_table("web_cache")

    op.drop_index("ix_source_records_fetched_at", table_name="source_records")
    op.drop_index("ix_source_records_external_ids", table_name="source_records")
    op.drop_index("uq_source_records_doi", table_name="source_records")
    op.drop_table("source_records")
