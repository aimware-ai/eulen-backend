"""Expand: a call in flight says whether Eulen pays for it

Revision ID: 0112
Revises: 0111
Created: 2026-12-29

**`call_exposures.absorbed`**, not null, false by default: whether Eulen pays for the call
whoever pays for its action (§18.6, §32.155). Nothing is taken from a student's purchased
credits before the work, so the 31-day cost ceiling reads what those credits are still owed, and a
student's own call in flight on an action they pay for is part of that. A call Eulen absorbs on
the same action is not: it is Eulen's money, and it counts under the ceiling at once. Until now
the two could not be told apart while both were in flight.

**Nothing is backfilled.** A row lives for the seconds its call is in flight, and every row
written before this is the student's own call for the ceiling's purposes, as it was counted.

**Expand-only (§30.4).** The previous version neither reads nor writes the column, and a row it
inserts takes the default.

**Renderable offline.** One `ADD COLUMN` with a constant default, rewriting no row.

**Rollback.** The downgrade drops the column and keeps every row.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0112"
down_revision: str | None = "0111"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "call_exposures",
        sa.Column("absorbed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("call_exposures", "absorbed")
