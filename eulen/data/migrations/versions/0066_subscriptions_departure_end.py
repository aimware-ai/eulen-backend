"""Expand: add `subscriptions.departure_end_requested_for`

Revision ID: 0066
Revises: 0065
Created: 2026-12-04

**Which Stripe subscription Stripe has confirmed it will end because its account was deleted**
(BLK-4, `eulen.billing.departures`). Deleting an account used to leave the student's card plan
renewing: nothing told Stripe, and a deleted account can no longer sign in to cancel it. The
deletion now asks Stripe to end the plan at its period end, a sweep asks again until Stripe has
answered, and this column is what the sweep reads to know it has: a deleted account whose plan
in force is not the subscription named here still has a plan to end.

**Nullable, no default, no backfill.** Null reads as "not yet ended", which is true of every
existing row: an account deleted before this revision still holds the plan its deletion never
ended, and the sweep's first pass ends it.

**Expand-migrate-contract (§30.4).** One added nullable column is backward-compatible with the
application version that precedes it, which never names it.

**Renderable offline.** One `ALTER TABLE`; `alembic upgrade --sql` shows it as it runs.

**Rollback.** The downgrade drops the column. What it discards is the record of which plans
Stripe confirmed it will end; Stripe itself keeps the instruction, and after re-upgrading the
sweep asks again for each deleted account's plan, which Stripe answers without change.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0066"
down_revision: str | None = "0065"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("departure_end_requested_for", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "departure_end_requested_for")
