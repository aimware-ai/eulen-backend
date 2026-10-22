"""The reservation reference `credit_ledger` keeps, and the index §4.2 asks for

Revision ID: 0048
Revises: 0047
Created: 2026-10-22

**Neither statement rewrites a row.** 0046's table is new, so nothing has been written
against it yet, and the two operations are a constraint dropped and an index created — both
of which leave the previous application version's statements valid. It never reads
`balance_movements` and never writes it.

**0046 created a foreign key the model never had.** `balance_movements.reservation_id`
points at `credit_ledger.reservation_id` in the database, but the column carries no
constraint in `eulen.accounts.metering`. Every other `reservation_id` in this schema is a
plain column for the same reason (`generations.reservation_id`, `ledger_lines.reservation_id`,
`deep_research_runs.reservation_id`): `credit_ledger` is append-only, and a record of what
happened must not become undeletable because a metering row enforces it. An insert carrying
that foreign key also takes a lock on the ledger row it names, from a transaction that is
already writing that row's state — the coupling the plain column avoids.

**What keeps the reference honest instead.** 0046's reason for the constraint was that the
apply writes the row it names and must not write one that is not there. That is the apply's
own guard, and it holds wherever the constraint would: `movements._land_asked` refuses an
asked-for movement that names no reservation, and `ledger.admit` / `ledger.extend_hold`
raise `LookupError` for a row that is missing or no longer open to the movement. The
difference is where a bad reference surfaces — in the apply's transaction, where it is
retried or escalated, rather than in the caller's insert.

**The index is §4.2's convention, and its absence is what made the drift visible.**
`UserScopedMixin` declares `user_id` indexed on every user-scoped table because
authorization filters on it in application code (§32.21); 0046 omitted it, so `alembic
check` reported the model and the migration set disagreeing. The composite
`ix_balance_movements_user_id_created_at` leads with the same column and is kept beside it,
exactly as `credit_ledger` keeps both: the narrow index serves every ownership filter, the
composite serves §25.2's history read.

The rollback restores the foreign key and drops the index, returning the schema to 0046's
shape. No movement row, ledger row or bucket is touched either way.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0048"
down_revision: str | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        "fk_balance_movements_reservation_id_credit_ledger",
        "balance_movements",
        type_="foreignkey",
    )
    op.create_index("ix_balance_movements_user_id", "balance_movements", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_balance_movements_user_id", table_name="balance_movements")
    op.create_foreign_key(
        "fk_balance_movements_reservation_id_credit_ledger",
        "balance_movements",
        "credit_ledger",
        ["reservation_id"],
        ["reservation_id"],
    )
