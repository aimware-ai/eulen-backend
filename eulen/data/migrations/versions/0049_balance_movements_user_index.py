"""The mixin's `user_id` index on `balance_movements`, which 0046 omitted

Revision ID: 0049
Revises: 0048
Created: 2026-10-22

**Expand-only** (§30.4). One index on one new table, which 0046 created; nothing is
rewritten, and the previous application version runs unchanged.

**What was missing.** `BalanceMovement` mixes in `UserScopedMixin`, whose `user_id` column
carries `index=True` (§4.2) — the index every read of a user-scoped table filters on (§32.21
enforces authorization in application code, not by RLS). Migration 0046 created the table and
its two composite indexes and left that one out, so the model and the migrated schema
disagreed: `alembic check` reported `add_index ix_balance_movements_user_id`. Every other
user-scoped table carries it, including `credit_ledger`, whose own migration (`0003`) creates
both `ix_credit_ledger_user_id_created_at` and `ix_credit_ledger_user_id`. This is the same
pair for the table that mirrors it.

**Why a new revision rather than an edit to 0046.** 0046 is merged and has been applied by
every environment and every branch that has run migrations; rewriting it would make the same
revision mean two different schemas depending on when it was applied. §30.4's expand-only
discipline applies to the migration set as much as to a single migration.

**No backfill.** An index on an existing column is built by the database as part of this
statement; there is no row to compute.

The rollback drops the index. The table, its rows and its two composite indexes are untouched.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_balance_movements_user_id", "balance_movements", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_balance_movements_user_id", table_name="balance_movements")
