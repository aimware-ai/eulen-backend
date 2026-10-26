"""`outbound_events` made readable on §23.4's recorded-time axis

Revision ID: 0055
Revises: 0054
Created: 2026-10-26

§23.4's reconciliation read gained a second axis: `recorded_since`/`recorded_until` filters,
orders and pages `outbound_events` on `(created_at, event_id)`. Three statements make that
axis trustworthy, and none of them rewrites a row or needs a backfill — the table held no
production rows when this shipped, and a row written before it keeps the instant it has.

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

**3. A row may not commit more than 300 seconds after it was inserted.** That closes the part
the default cannot: the time between the insert and the commit. A deferred constraint trigger
runs at `COMMIT` and refuses the whole transaction when the row it just wrote is older than
the deadline — the event and the state change it announces fail together, which is the
outbox's own atomicity (§23.3) applied to time. The invariant it buys is the one a reader
needs: **a row is visible no later than `created_at` + 300 s + commit latency**, so a sweep
whose lower bound sits more than that behind the previous upper bound cannot miss a row.
Track A re-reads an hour. This is bounded in the database rather than in an engine-wide
`transaction_timeout`/`statement_timeout`/`idle_in_transaction_session_timeout`: those would
govern every transaction the product runs, not the one kind that owes a row to this read, and
`transaction_timeout` does not exist before Postgres 17 and this project declares no minimum
Postgres version.

**Locks.** The index build takes a `SHARE` lock, the trigger a `SHARE ROW EXCLUSIVE` lock and
the default change an `ACCESS EXCLUSIVE` lock, all held until the migration commits: writes to
`outbound_events` — registrations and plan changes among them (§23.3) — wait for it. The table
holds one row per emitted event and nothing here scans it, so the wait is the DDL's own, which
is why this is a plain `CREATE INDEX` like every other index in the schema rather than a
`CONCURRENTLY` build.

The rollback removes all three and returns the schema to 0054's shape. No event row is touched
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

COMMIT_DEADLINE_SECONDS = 300
"""How long after its insert a row may still commit. Bounded well inside Track A's one-hour
re-read (`reconciliation._EULEN_WINDOW_OVERLAP`) so the two together leave no gap; every writer
records its event in a transaction that commits within seconds."""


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
    op.execute(
        """
        CREATE FUNCTION outbound_events_commit_deadline() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF clock_timestamp() - NEW.created_at
                    > CAST(TG_ARGV[0] AS integer) * interval '1 second' THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'outbound event ' || NEW.event_id || ' was recorded more than '
                        || TG_ARGV[0] || ' seconds before its transaction committed',
                    HINT = 'The reconciliation read relies on a row becoming visible within '
                        || 'this deadline of its created_at.';
            END IF;
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        f"""
        CREATE CONSTRAINT TRIGGER outbound_events_commit_deadline
        AFTER INSERT ON outbound_events
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION outbound_events_commit_deadline({COMMIT_DEADLINE_SECONDS})
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER outbound_events_commit_deadline ON outbound_events")
    op.execute("DROP FUNCTION outbound_events_commit_deadline()")
    op.alter_column(
        "outbound_events",
        "created_at",
        existing_type=sa.DateTime(timezone=True),
        existing_nullable=False,
        server_default=sa.text("now()"),
    )
    op.drop_index(op.f("ix_outbound_events_created_at_event_id"), table_name="outbound_events")
