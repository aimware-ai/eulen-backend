"""Expand: an institution's history says how many seats were added, and how many keys replaced

Revision ID: 0104
Revises: 0103
Created: 2026-12-23

The founders' answers of 2026-12-21: an institution can add seats during its term, on new keys that
end on the same date as the rest. Until now provisioning always made a new institution, and a lost
key list had no remedy.

**`institution_event_kind`** gains `seats_added` and `keys_replaced`. Both are operator kinds, so
`operator_attributed` already requires who acted and on what evidence.

**`institution_events.seats` and `.discount`**, both nullable. `institutions.seat_count` now grows,
so each provisioning and addition records its own count and the discount those seats were sold at,
which is what each invoice reconciles against. A replacement records how many keys it issued.

**Two checks.** `seats` is positive, and never on an event that issues no keys; a discount is always
of some seats. The first names the kinds that may *not* carry a count, because Postgres refuses a
new enum value inside the transaction that added it.

**Nothing is backfilled.** An institution provisioned before this keeps its first count in
`institutions.seat_count` less what its history adds, and its discount in `institutions.discount`.

**Expand-only (§30.4).** The previous version writes neither column nor kind, and reads a kind it
does not know as unknown (`read_tolerant_enum`). It would still redeem added seats: they are
ordinary rows.

**Renderable offline.** DDL only.

**Rollback.** The downgrade drops the columns, and with them how many seats each event was about.
The events, the seats and their keys stay. The two labels stay on the type: Postgres cannot remove
one.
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
    op.execute("ALTER TYPE institution_event_kind ADD VALUE IF NOT EXISTS 'seats_added'")
    op.execute("ALTER TYPE institution_event_kind ADD VALUE IF NOT EXISTS 'keys_replaced'")
    op.add_column("institution_events", sa.Column("seats", sa.Integer(), nullable=True))
    op.add_column("institution_events", sa.Column("discount", sa.Numeric(5, 4), nullable=True))
    op.create_check_constraint(
        "seats_only_where_keys_were_issued",
        "institution_events",
        "(seats IS NULL OR seats > 0) AND (seats IS NULL OR kind NOT IN ('lapsed', 'renewed', "
        "'admin_designated', 'invoice_paid', 'invoice_payment_failed'))",
    )
    op.create_check_constraint(
        "discount_is_of_seats", "institution_events", "discount IS NULL OR seats IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_constraint("discount_is_of_seats", "institution_events", type_="check")
    op.drop_constraint("seats_only_where_keys_were_issued", "institution_events", type_="check")
    op.drop_column("institution_events", "discount")
    op.drop_column("institution_events", "seats")
