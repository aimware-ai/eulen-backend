"""Contract: drop `credits_settled` from research runs and Council sessions

Revision ID: 0115
Revises: 0114
Created: 2026-12-30

**Two columns no code ever gave a value or used** (founder's instruction, 2026-12-30, §32.157).
`deep_research_runs.credits_settled` and `council_sessions.credits_settled` came with their
tables in 0009. What a run or a session cost is its action on `credit_ledger`, found by
`reservation_id`, and nothing ever copied it here.

`task_runs.credits_settled` is another column on another table. It is what a scheduled run
was charged, it is in use, and this migration does not touch it.

**Separated from the code by a release** (§30.4). The release before this one stopped mapping
the two columns, so the version running while this migration runs neither selects nor writes
either.

**What is discarded.** Nothing: with no writer in any release, each row holds null.

**No index and no constraint names either**, so nothing else goes with them.

**It does not wait long for a table.** Each `DROP COLUMN` needs its table to itself, and both
are taken in one transaction while the previous version is serving. Rather than queue every
read of a run or a session behind itself, the migration gives up after `LOCK_TIMEOUT` and
fails the deploy, changing nothing. The deploy is run again.

**Renderable offline.** Two `DROP COLUMN`s; `alembic upgrade --sql` shows them as they run.

**Rollback.** A deploy of the previous image needs no downgrade: it maps neither column. The
downgrade restores both in the shape 0009 gave them, nullable and null.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0115"
down_revision: str | None = "0114"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES: tuple[str, ...] = ("deep_research_runs", "council_sessions")
"""The two tables that lose `credits_settled`. `task_runs` is not one of them."""

LOCK_TIMEOUT = "5s"
"""How long the migration waits for a table before it fails the deploy instead of queueing
requests behind itself."""


def upgrade() -> None:
    op.execute(f"SELECT set_config('lock_timeout', '{LOCK_TIMEOUT}', true)")
    for table in TABLES:
        op.drop_column(table, "credits_settled")


def downgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("credits_settled", sa.Numeric(18, 6), nullable=True))
