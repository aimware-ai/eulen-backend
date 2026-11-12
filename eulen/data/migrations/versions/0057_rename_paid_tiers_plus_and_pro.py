"""The paid plans are renamed: Mach becomes Plus, Escape becomes Pro

Revision ID: 0057
Revises: 0056
Created: 2026-11-08

**Why** (founder decision, 2026-11-08, `EULEN_BACKEND_ARCHITECTURE.md` §32.107). The plan names
are stored values of one Postgres enum, `subscription_tier`, shared by `subscriptions`,
`entitlement_snapshots` and `institutions`.

`RENAME VALUE` rewrites the type's label in the catalog, so every stored row reads as the new
name at once, with no table rewrite and no scan. It takes a brief lock on the type only.

**Stripe is not touched here.** A subscription's plan is resolved from the configured price ids
(`STRIPE_PRICE_PLUS_*`, `STRIPE_PRICE_PRO_*`), which an operator sets per environment.

The rollback restores the two labels.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0057"
down_revision: str | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE subscription_tier RENAME VALUE 'mach' TO 'plus'")
    op.execute("ALTER TYPE subscription_tier RENAME VALUE 'escape' TO 'pro'")


def downgrade() -> None:
    op.execute("ALTER TYPE subscription_tier RENAME VALUE 'plus' TO 'mach'")
    op.execute("ALTER TYPE subscription_tier RENAME VALUE 'pro' TO 'escape'")
