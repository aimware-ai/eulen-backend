"""Expand: add `subscriptions.ends_at_period_end` and `subscriptions.pending_stripe_subscription_id`

Revision ID: 0069
Revises: 0068
Created: 2026-12-07

**Whether a card plan is set to end at its period end** (`ends_at_period_end`). A cancellation in
the billing portal keeps a plan `active` until its period ends, so without this the plan surface
could only say "renews on" a date the plan in fact ends on (eulen-frontend
`docs/design/21-plans-usage-billing-architecture.md` §15, G2). Written from each
`customer.subscription.created` and `.updated` that moves the plan, and false on every plan no
card pays for.

**A subscription whose first payment had not completed** (`pending_stripe_subscription_id`, G6
and G7). Stripe creates a subscription before its first invoice is paid. Recording such a
subscription as the plan left an account "paused" on a plan it never had, and put a seat holder
who was buying a plan of their own back on the seat, where the payment that then completed was
ignored. The subscription is named here instead, and its first entitled event applies it.

**`ends_at_period_end` is `NOT NULL DEFAULT false`.** The server default fills every existing row
in the same statement. False is what every existing row already displayed ("renews"), and the
next `customer.subscription.updated` for a plan that is set to end records it. **The pending
column is nullable with no default**: null reads as "nothing pending", which is true of every
existing row, because nothing recorded one before this revision.

**Expand-migrate-contract (§30.4).** Two added columns, one carrying a server default, are
backward-compatible with the application version that precedes it, which names neither.

**Renderable offline.** Two `ALTER TABLE`s; `alembic upgrade --sql` shows them as they run.

**Rollback.** The downgrade drops both columns. What it discards is which card plans are set to
end — the next subscription event for each records it again — and which unpaid subscriptions are
pending, which the application before this revision never reads.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0069"
down_revision: str | None = "0068"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column(
            "ends_at_period_end", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.add_column(
        "subscriptions",
        sa.Column("pending_stripe_subscription_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "pending_stripe_subscription_id")
    op.drop_column("subscriptions", "ends_at_period_end")
