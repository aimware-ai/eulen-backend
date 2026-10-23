"""`balance_movements.user_id` indexed, as every user-scoped table is

Revision ID: 0048
Revises: 0047
Created: 2026-10-23

**One statement, and it rewrites no row.** 0046's table is new and nothing has been written
against it, so an index created over it leaves the previous application version's statements
valid. This revision never reads `balance_movements` and never writes it.

**Why the index is missing.** `UserScopedMixin` declares `user_id` indexed on every
user-scoped table, because authorization filters on it in application code (§32.21); 0046
created `balance_movements` without it, so `alembic check` reported the model and the
migration set disagreeing. The composite `ix_balance_movements_user_id_created_at` leads with
the same column and is kept beside it, exactly as `credit_ledger` keeps both: the narrow index
serves every ownership filter, the composite serves §25.2's history read.

**The reservation reference is 0046's, and it stays.** `balance_movements.reservation_id`
carries a foreign key onto `credit_ledger.reservation_id`, because the apply writes the row it
names and must not write one that is not there. `eulen.accounts.metering` declares that
constraint, so the model and the schema agree. This revision neither creates nor drops it.

The rollback drops the index and returns the schema to 0046's shape. No movement row, ledger
row or bucket is touched either way.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0048"
down_revision: str | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_balance_movements_user_id", "balance_movements", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_balance_movements_user_id", table_name="balance_movements")
