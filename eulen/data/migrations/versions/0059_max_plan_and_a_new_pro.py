"""A third paid plan: today's Pro becomes Max, and a new Pro sits between it and Plus

Revision ID: 0059
Revises: 0058
Created: 2026-11-10

**Why** (founder decision, `EULEN_BACKEND_ARCHITECTURE.md` §32.109). The plan names are stored
values of one Postgres enum, `subscription_tier`, shared by `subscriptions`,
`entitlement_snapshots` and `institutions`.

Every stored row that says `pro` was sold the top plan, so `RENAME VALUE` makes it read `max`
without touching a table. `pro` is then added as a new label, which no row holds yet. A value
added with `ADD VALUE` cannot be used in the transaction that adds it, and nothing here uses it.

**The rollback.** A row on the new Pro cannot be represented in the old type, so it is moved up
to the top plan first, and the two labels return to what they were. Postgres cannot drop a label
from an enum, so the new one is renamed aside, and a later upgrade takes it back rather than
adding a second.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0059"
down_revision: str | None = "0058"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("subscriptions", "tier"),
    ("entitlement_snapshots", "from_tier"),
    ("entitlement_snapshots", "to_tier"),
    ("institutions", "tier"),
    ("seat_fallback_consents", "tier"),
)


_RETIRED = "retired_middle_plan"


def _label_exists(label: str) -> bool:
    return bool(
        op.get_bind().scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_enum e JOIN pg_type t ON e.enumtypid = t.oid "
                "WHERE t.typname = 'subscription_tier' AND e.enumlabel = :label)"
            ),
            {"label": label},
        )
    )


def upgrade() -> None:
    op.execute("ALTER TYPE subscription_tier RENAME VALUE 'pro' TO 'max'")
    if _label_exists(_RETIRED):
        op.execute(f"ALTER TYPE subscription_tier RENAME VALUE '{_RETIRED}' TO 'pro'")
    else:
        op.execute("ALTER TYPE subscription_tier ADD VALUE 'pro' BEFORE 'max'")


def downgrade() -> None:
    for table, column in _COLUMNS:
        op.execute(f"UPDATE {table} SET {column} = 'max' WHERE {column} = 'pro'")
    op.execute(f"ALTER TYPE subscription_tier RENAME VALUE 'pro' TO '{_RETIRED}'")
    op.execute("ALTER TYPE subscription_tier RENAME VALUE 'max' TO 'pro'")
