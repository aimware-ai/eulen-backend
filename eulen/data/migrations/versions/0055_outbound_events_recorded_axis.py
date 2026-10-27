"""`outbound_events` made readable on §23.4's recorded-time axis

Revision ID: 0055
Revises: 0054
Created: 2026-10-26

§23.4's reconciliation read gained a second axis: `recorded_since`/`recorded_until` filters,
orders and pages `outbound_events` on `(created_at, event_id)`. Two statements make that axis
trustworthy, and neither rewrites a row or needs a backfill — the table held no production rows
when this shipped, and a row written before it keeps the instant it has.

**1. The composite index** is the read's access path — without it the nightly sweep sorts the
whole table to return one page. The previous application version keeps reading the table
exactly as it did; the index changes no statement's meaning, only the plan behind one.
`since`/`until` over `(occurred_at, event_id)` deliberately gets none: Track A reads only the
recorded axis, so indexing the old one would be maintenance cost for a read nobody runs.

**2. `created_at` defaults to `clock_timestamp()`, not `now()`.** `now()` is the instant the
*transaction* began. A transaction that waits on a lock, or does other work, before it records
its event would stamp the row with an instant long before the insert — and a sweep that had
already passed that instant would never look again. `clock_timestamp()` is the instant the
`INSERT` ran, so time spent before the event is recorded cannot age the row.

**What is not here: the time between the insert and the commit.** That is bounded by the
recording transaction's own Postgres timeouts, which `Outbox.record` sets with `SET LOCAL`
semantics (§32.64), not by anything in the schema: a deferred constraint trigger was built and
measured for it, and withdrawn, because §32.67 admits no database function in the schema.

**Locks.** The index build takes a `SHARE` lock and the default change an `ACCESS EXCLUSIVE`
lock, both held until the migration commits: writes to `outbound_events` — registrations and
plan changes among them (§23.3) — wait for it. The table holds one row per emitted event and
nothing here scans it, so the wait is the DDL's own, which is why this is a plain
`CREATE INDEX` like every other index in the schema rather than a `CONCURRENTLY` build.

The rollback removes both and returns the schema to 0054's shape. No event row is touched
either way.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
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
    op.alter_column(
        "outbound_events",
        "created_at",
        existing_type=sa.DateTime(timezone=True),
        existing_nullable=False,
        server_default=sa.text("clock_timestamp()"),
    )


def downgrade() -> None:
    op.alter_column(
        "outbound_events",
        "created_at",
        existing_type=sa.DateTime(timezone=True),
        existing_nullable=False,
        server_default=sa.text("now()"),
    )
    op.drop_index(op.f("ix_outbound_events_created_at_event_id"), table_name="outbound_events")
