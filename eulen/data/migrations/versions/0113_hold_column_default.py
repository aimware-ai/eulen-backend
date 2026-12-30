"""Expand: an action's row no longer has to say what it held

Revision ID: 0113
Revises: 0112
Created: 2026-12-30

**`credit_ledger.estimated_credits` defaults to zero.** It was what an action held before its
work, and nothing has been held since §32.155. The release after this one stops mapping the
column, with the five others nothing writes (§32.156), so a row it inserts does not name it.
The column is not null and had no default, so that insert would be refused; with the default
it rests at zero, which is what this release and the one before write there themselves.

**A release ahead of the code that needs it.** Only `api` runs migrations, as it deploys. The
workers start on their own, and they admit work too. Code that leaves the column out, shipped
beside this migration, could start on a worker before the migration had run, and every action
admitted there would be refused. So this release changes no code.

**Expand-only (§30.4).** The previous version writes the column on every row and is not
affected by a default it never needs.

**It does not wait long for the table.** Setting a default needs `credit_ledger` to itself for
an instant, while the running version serves. A turn that has read the ledger on its request's
connection and then admits on a second one would hold the table and wait behind this
migration, which Postgres cannot see as a deadlock; every ledger query would then queue until
the deploy timed out. So the migration gives up after `LOCK_TIMEOUT` and fails the deploy
instead, changing nothing. The deploy is run again.

**Renderable offline.** One `ALTER COLUMN ... SET DEFAULT`, rewriting no row.

**Rollback.** The downgrade takes the default away and changes no row. It belongs with a deploy
of an image that writes the column itself.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0113"
down_revision: str | None = "0112"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


LOCK_TIMEOUT = "5s"
"""How long the migration waits for the table before it fails the deploy instead of queueing
the ledger behind itself."""


def upgrade() -> None:
    op.execute(f"SELECT set_config('lock_timeout', '{LOCK_TIMEOUT}', true)")
    op.alter_column("credit_ledger", "estimated_credits", server_default=sa.text("0"))


def downgrade() -> None:
    op.alter_column("credit_ledger", "estimated_credits", server_default=None)
