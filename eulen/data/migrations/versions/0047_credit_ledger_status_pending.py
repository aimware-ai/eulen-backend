"""A hold's first phase: `credit_ledger_status` gains `pending`

Revision ID: 0047
Revises: 0046
Created: 2026-10-22

**Expand-only** (§30.4). One enum value, never used by this migration (Postgres refuses a
new value inside the transaction that added it — migration 0007's own note), so the previous
application version runs unchanged: it never writes `pending` and never reads it.

**What the value is.** An admission has to write its `credit_ledger` row *before* the bucket
debits it, or a process that dies between the two leaves credits gone with no record of why;
and the debit has to come after that row commits, or a transaction that rolls back leaves the
credits gone anyway. `pending` is the state in between — the row exists, the action holds
nothing, and the answer is still coming (`eulen.accounts.movements`).

**Why an enum value and not a timestamp.** `reserved`, `settled` and `released` are already
the states every other metered path branches on, and all of them read `is not reserved` as "not
open". A row that is not yet a hold is exactly that, so it needs no second flag beside the
status to be ignored correctly: `settle`, `release`, `extend_hold` and `stranded` cannot touch
it. A `hold_applied_at` column would be a second answer to "may this row be booked against",
and the two would eventually disagree.

The rollback leaves the value in place. Postgres has no `ALTER TYPE ... DROP VALUE`, and
removing it would mean recreating the type and rewriting every column that uses it — against
live data, in a rollback, which is the one moment §30.4 exists to keep safe. An unused enum
member costs nothing.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0047"
down_revision: str | None = "0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The admission's first phase (see the module docstring). Not used anywhere in this
    # migration, for the reason given above.
    op.execute("ALTER TYPE credit_ledger_status ADD VALUE IF NOT EXISTS 'pending'")


def downgrade() -> None:
    # Deliberately nothing: an enum member cannot be dropped without recreating the type.
    # See the module docstring.
    pass
