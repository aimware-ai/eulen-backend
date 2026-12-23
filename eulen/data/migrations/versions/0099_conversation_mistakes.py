"""Expand: a card set made from a conversation, for what the student could not answer in it

Revision ID: 0099
Revises: 0098
Created: 2026-12-23

**`card_set_source_kind` gains `thread`** — the set that holds what a student missed in one
conversation (§32.138), found by its conversation. The mistakes themselves need no table: each is a
card whose latest answer was wrong, in `card_attempts` as every other.

**Expand-only** (§30.4). The application version before this one never writes the value. It does
not know it either, so going back to that version once such a set exists means running the
downgrade. `ADD VALUE` is allowed in the migration's transaction because nothing here writes it.

**Renderable offline.** DDL only.

**Rollback.** The downgrade makes each such set one with no source: its cards and their answers
stay. The label stays on the type: Postgres cannot remove one, and an unused label changes nothing.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0099"
down_revision: str | None = "0098"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE card_set_source_kind ADD VALUE IF NOT EXISTS 'thread'")


def downgrade() -> None:
    op.execute(
        "UPDATE card_sets SET source_kind = NULL, source_id = NULL"
        " WHERE source_kind::text = 'thread'"
    )
