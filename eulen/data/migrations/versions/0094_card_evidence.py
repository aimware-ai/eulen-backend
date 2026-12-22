"""Expand: what each card rests on, the pages a set was made from, and key-term sets

Revision ID: 0094
Revises: 0092
Created: 2026-12-22

**`cards.explanation`** — why a card's answer is right, in a sentence or two (§16.3).

**`cards.source_quote`, `source_page`, `source_title`, `source_document_id`** — the words of the
material a card rests on, where they are, and what they are from. Written only where the words were
found in the material the card was made from (`workspace/card_material.py`), so
`ck_cards_source_reference` holds a page, a title or a document to a quotation. `source_document_id`
is not a foreign key, for the reason `card_sets.source_id` is none: a source the student later
removes must not take their card with it.

**`card_sets.source_first_page`, `source_last_page`** — the pages of a file the student chose
to make a set from.

**`card_set_kind` gains `terms`** — a set whose cards are a term and its definition.

**`ix_card_attempts_card_id`** — finding a card's answers by the card, which removing one card and
reading the cards last answered wrong both do.

**Expand-only** (§30.4). Every column is nullable, so Postgres rewrites no row, and the application
version before this one neither reads nor writes any of them. It does not know the kind `terms`,
so going back to it once such a set exists means running the downgrade. `ADD VALUE` is allowed in
the migration's transaction because nothing here writes the new value.

**Renderable offline.** DDL only.

**Rollback.** The downgrade makes every `terms` set a `flashcards` one — its cards are flashcards,
so it is studied as before — and drops the columns. The label stays on the type: Postgres cannot
remove one, and an unused label changes nothing.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0094"
down_revision: str | None = "0092"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE card_set_kind ADD VALUE IF NOT EXISTS 'terms'")
    op.add_column("cards", sa.Column("explanation", sa.String(), nullable=True))
    op.add_column("cards", sa.Column("source_quote", sa.String(), nullable=True))
    op.add_column("cards", sa.Column("source_page", sa.Integer(), nullable=True))
    op.add_column("cards", sa.Column("source_title", sa.String(), nullable=True))
    op.add_column(
        "cards", sa.Column("source_document_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_check_constraint(
        "source_reference",
        "cards",
        "source_quote IS NOT NULL OR (source_page IS NULL AND source_title IS NULL"
        " AND source_document_id IS NULL)",
    )
    op.add_column("card_sets", sa.Column("source_first_page", sa.Integer(), nullable=True))
    op.add_column("card_sets", sa.Column("source_last_page", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "source_pages",
        "card_sets",
        "(source_first_page IS NULL) = (source_last_page IS NULL)"
        " AND (source_first_page IS NULL"
        " OR (source_first_page >= 1 AND source_last_page >= source_first_page))",
    )
    op.create_index("ix_card_attempts_card_id", "card_attempts", ["card_id"])


def downgrade() -> None:
    op.drop_index("ix_card_attempts_card_id", table_name="card_attempts")
    op.drop_constraint("source_pages", "card_sets", type_="check")
    op.drop_column("card_sets", "source_last_page")
    op.drop_column("card_sets", "source_first_page")
    op.drop_constraint("source_reference", "cards", type_="check")
    op.drop_column("cards", "source_document_id")
    op.drop_column("cards", "source_title")
    op.drop_column("cards", "source_page")
    op.drop_column("cards", "source_quote")
    op.drop_column("cards", "explanation")
    op.execute("UPDATE card_sets SET kind = 'flashcards' WHERE kind::text = 'terms'")
