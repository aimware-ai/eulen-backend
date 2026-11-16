"""Contract: drop `recaps.shareable`

Revision ID: 0061
Revises: 0060
Created: 2026-11-16

**The column was never read or written.** Migration 0011 created it `NOT NULL DEFAULT true` to say
whether a share card may be produced from a recap. Nothing ever set it, so it was true on every
row, and nothing ever read it: no route returned it, no job consulted it, and no client or
integration references it (Eulen's own code, its API surface, the Aimware backend and frontend,
and Track A's event contract were all searched, 2026-11-16). §17.3's guarantee, that the full recap
is the student's first and never behind a share, holds by construction in `eulen/retention/recap.py`
and `GET /v1/dashboard`, which return the whole recap; a flag that can only ever be true expresses
nothing about it. The model stops mapping the column in the same commit
(`eulen.services.models.Recap`).

**Why one release rather than two.** §30.4 separates a destructive drop from the code change that
stopped using a column by one release, so a running previous version never selects a column that
is gone. Eulen has not launched (founder, 2026-11-16), so no running version maps it, and the
separation protects nothing — 0039's reasoning, for the same situation.

**No information is discarded.** Every value the column held was the server default, `true`.

**Renderable offline.** One `ALTER TABLE`; `alembic upgrade --sql` shows it as it runs.

**Rollback.** The downgrade restores the column exactly as 0011 created it: `NOT NULL` with the
server default `true`, which fills every existing row with the only value it ever held.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0061"
down_revision: str | None = "0060"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("recaps", "shareable")


def downgrade() -> None:
    op.add_column(
        "recaps",
        sa.Column("shareable", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
