"""`outbound_events` indexed for §23.4's recorded-time axis

Revision ID: 0055
Revises: 0054
Created: 2026-10-26

**One statement, and it rewrites no row.** §23.4's reconciliation read gained a second
axis: `recorded_since`/`recorded_until` filters, orders and pages `outbound_events` on
`(created_at, event_id)`, and this composite is that read's access path — without it the
nightly sweep sorts the whole table to return one page. The previous application version
keeps reading the table exactly as it did; the index changes no statement's meaning, only
the plan behind one of them.

**The build takes a `SHARE` lock, so writes to `outbound_events` wait while it runs.** The
outbox is written inside the registration and plan-change transactions (§23.3), so those
wait with it. The table holds one row per emitted event and the build is a single pass over
it, which is why this is a plain `CREATE INDEX` like every other index in this schema rather
than a `CONCURRENTLY` build that would need a transaction of its own.

**The occurred axis deliberately carries no index of its own.** `since`/`until` over
`(occurred_at, event_id)` seq-scans and sorts today, as it always has. This change adds the
recorded axis; indexing the old one is a separate decision and not part of it.

The rollback drops the index and returns the schema to 0054's shape. No event row is
touched either way.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0055"
down_revision: str | None = "0054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        op.f("ix_outbound_events_created_at_event_id"),
        "outbound_events",
        ["created_at", "event_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_outbound_events_created_at_event_id"), table_name="outbound_events")
