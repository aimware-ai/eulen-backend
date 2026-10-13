"""`credit_action` gains `writer_draft`

Revision ID: 0103
Revises: 0102
Created: 2026-10-13

**Expand-only** (§30.4). `ADD VALUE` adds an enum member and backfills nothing — no existing row
can hold it, and an older application version never writes it — so the previous version runs
unchanged against this schema.

**Why the value is needed at all.** `Action.WRITER_DRAFT` is what §16.2's assistant drafting and
§16.3's card generation hold and are charged against, and `credit_action` is the column each
ledger row carries. Without this the writes would fail at the type level the moment a student
asked for an edit.

**Why a new action rather than `agent_task`.** `entitlements._includes` gates `Action.AGENT_TASK`
on `agent_tasks`, which is Escape's alone (§14.1). Drafting is not: `EULEN_UX_BLUEPRINT.md` §10.2
gives Idle prose drafting and §16.2 gives Mach and Escape all three sub-editors. Charging a draft
as an agent-task run made the document canvas a paid tier's feature under the name of one the
blueprint grants at every tier — a fact that only became visible when the routes were exercised
at Mach, which is what found this.

**No downgrade.** Postgres has no `ALTER TYPE ... DROP VALUE`, and recreating the type to remove
one would rewrite every ledger row that uses any of them — the same reasoning 0007, 0009, 0012
and 0018 record. The value is left in place, unused, which is what Migration 0018's own
`document_export` already is (`MERGE_RECONCILIATION.md`).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0103"
down_revision: str | None = "0102"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE credit_action ADD VALUE IF NOT EXISTS 'writer_draft'")


def downgrade() -> None:
    """Nothing to undo: Postgres cannot drop an enum value, and recreating the type to remove
    one would rewrite every row that uses any of them."""
