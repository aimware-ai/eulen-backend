"""Durable retry for a Stripe event: `stripe_events` gains a recovery budget

Revision ID: 0049
Revises: 0048
Created: 2026-10-22

**Expand-only** (§30.4). Three columns, each with a constant default Postgres applies without
rewriting the table, and the previous application version runs unchanged: it never names any
of them, so every row it writes takes "no recovery attempted yet".

**Why.** `attempts` was two things at once — the diagnostic count and the retry budget — and
because both the worker's fast path and the sweeper incremented it, a transient processor
failure spent the whole budget in roughly twenty-five minutes (five fast retries seconds
apart, then sweeps every five minutes). The row then stayed `processed_at IS NULL` and simply
stopped being selected: an event Stripe had delivered, Eulen had acknowledged, and no
component would ever apply again, with nothing raised to say so (§19.2, §24.3).

`recovery_attempts` bounds the *sweeper's* retries, so the budget is measured in hours rather
than in seconds; `next_attempt_at` spaces them (`eulen.billing.jobs.RECOVERY_DELAYS`);
`exhausted_at` is the terminal mark that turns the last failure into an alert instead of a
silence. `attempts` keeps its diagnostic meaning on both paths and bounds nothing.

**No index, deliberately.** The sweep's predicate is `processed_at IS NULL`, which the
existing `ix_stripe_events_processed_at_created_at` already ranges over, and the unprocessed
set is normally empty — the two new conditions filter a handful of rows in memory. A partial
index over the three new columns would be a second structure to maintain for a query nothing
has measured as slow.

**No backfill, and that is the honest choice.** A row that was already abandoned under the
old budget reads as never having been retried, which is true of the new budget but hides the
old one's exhaustion. Rows are recoverable by clearing `next_attempt_at`/`exhausted_at`, and
no deployment carried live traffic when this shipped, so there is no abandoned event in
existence to repair.

The rollback drops the three columns; `attempts` and `last_error` still say what happened.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "stripe_events",
        sa.Column("recovery_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "stripe_events",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "stripe_events",
        sa.Column("exhausted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("stripe_events", "exhausted_at")
    op.drop_column("stripe_events", "next_attempt_at")
    op.drop_column("stripe_events", "recovery_attempts")
