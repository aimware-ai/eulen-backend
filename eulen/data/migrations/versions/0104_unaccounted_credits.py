"""Record what a swept action may have spent and cannot now measure: `unaccounted_credits`

Revision ID: 0104
Revises: 0103
Created: 2026-10-13

**Expand-only** (§30.4). One nullable column; nothing is written, rewritten or backfilled. The
previous application version runs unchanged against this schema — it never reads the column and
every insert it makes leaves it null.

**Why not backfill, and why that is the honest choice.** An existing released row cannot be
classified: a swept hold and an action that failed cleanly before spending anything both carry
`absorbed_usd = 0`, and nothing in the row distinguishes them — which is the ambiguity this
column exists to end, going forward. Guessing at that boundary in a backfill would invent spend
against real actions; leaving it null says only that the fact was not recorded, which is what was
true.

**What the figure is.** An upper bound, not a measurement: the action's hold — written by
`open_reservation` before any work starts, which is why it survives a hard kill — less whatever
the action did manage to record before it died. Null on every action whose outcome is known, and
cleared when work reports in late and the unknown resolves (`CreditService._write_late`).
Read by `tools.reconcile_invoice`, so a divergence between the recorded total and the provider's
invoice can be read against the part of it that could not be recorded (§24.3.1).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0104"
down_revision: str | None = "0103"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A credit column: `numeric(18, 6)`, the same shape and scale as every other one on this
    # table (`0003_subscriptions_metering_and_the_cost_ledger`), so a bound and a measurement are
    # the same quantity and can be summed together.
    op.add_column(
        "credit_ledger", sa.Column("unaccounted_credits", sa.Numeric(18, 6), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("credit_ledger", "unaccounted_credits")
