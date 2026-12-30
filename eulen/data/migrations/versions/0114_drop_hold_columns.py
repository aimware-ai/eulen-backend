"""Contract: drop the six columns that recorded what was held before the work

Revision ID: 0114
Revises: 0113
Created: 2026-12-30

**The contract step §32.155 left owed** (§30.4's expand, migrate, contract; founder's go-ahead,
2026-12-30, §32.156). Until §32.155 an action took credits before its work, a settled turn
kept some back for its post-turn work, and a run or a session recorded what it reserved.
Nothing has been held since. Dropped here:

- `credit_ledger.estimated_credits`, `retained_credits`, `retention_charged_credits` and
  `retention_closed_at`;
- `deep_research_runs.credits_reserved` and `council_sessions.credits_reserved`.

**Separated from the code by a release.** The release before this one stopped mapping the six
columns and removed the code that read them, and the release before that (0113) let a row be
written without `estimated_credits`. So the version running while this migration runs neither
selects nor writes any of them.

**What is discarded, and why that is accepted.** On rows closed before §32.155: the size of
the hold an action took, a turn's retention and what was used of it, and what a run or a
session reserved. No charge or balance is derived from them: an action's charge is the sum of
its lines. Before the columns were unmapped, production's sweep had found nothing still held
on every run since holds stopped (§32.156).

**No index and no constraint names any of the six**, so nothing else goes with them.

**It does not wait long for a table.** Each `DROP COLUMN` needs its table to itself, and the
three are taken in one transaction while the previous version is serving. A request that reads
`council_sessions` or `deep_research_runs` and then opens its action on a second connection
could hold one table and wait on `credit_ledger` behind this migration, which Postgres cannot
see as a deadlock; every ledger query would then queue until the deploy timed out. So the
migration gives up after `LOCK_TIMEOUT` and fails the deploy instead, changing nothing. The
deploy is run again.

**Renderable offline.** Six `DROP COLUMN`s; `alembic upgrade --sql` shows them as they run.

**Rollback.** A deploy of the previous image needs no downgrade: it maps none of the six. The
downgrade restores the columns in the shape 0113 left them, empty: `estimated_credits` not
null and zero on every row, the others null. The dropped values are not restored.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0114"
down_revision: str | None = "0113"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DROPPED: tuple[tuple[str, str], ...] = (
    ("credit_ledger", "estimated_credits"),
    ("credit_ledger", "retained_credits"),
    ("credit_ledger", "retention_charged_credits"),
    ("credit_ledger", "retention_closed_at"),
    ("deep_research_runs", "credits_reserved"),
    ("council_sessions", "credits_reserved"),
)


LOCK_TIMEOUT = "5s"
"""How long the migration waits for a table before it fails the deploy instead of queueing
the ledger behind itself."""


def upgrade() -> None:
    op.execute(f"SELECT set_config('lock_timeout', '{LOCK_TIMEOUT}', true)")
    for table, column in DROPPED:
        op.drop_column(table, column)


def downgrade() -> None:
    op.add_column(
        "credit_ledger",
        sa.Column(
            "estimated_credits", sa.Numeric(18, 6), server_default=sa.text("0"), nullable=False
        ),
    )
    op.add_column("credit_ledger", sa.Column("retained_credits", sa.Numeric(18, 6), nullable=True))
    op.add_column(
        "credit_ledger", sa.Column("retention_charged_credits", sa.Numeric(18, 6), nullable=True)
    )
    op.add_column(
        "credit_ledger", sa.Column("retention_closed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "deep_research_runs", sa.Column("credits_reserved", sa.Numeric(18, 6), nullable=True)
    )
    op.add_column(
        "council_sessions", sa.Column("credits_reserved", sa.Numeric(18, 6), nullable=True)
    )
