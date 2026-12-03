"""Expand: add `users.reduce_motion`

Revision ID: 0063
Revises: 0062
Created: 2026-12-03

**Whether the student turned on Eulen's own "Reduce motion", stored per account** (founder
decision D10, 2026-11-21; eulen-frontend `docs/design/09-motion.md` §5). The server never acts
on it and reads the column nowhere but the account body (`GET /v1/me`); `PATCH
/v1/me/preferences` sets it. The client reduces motion when this is on or the device asks for
it, so `false` means "follow the device". Stored on the account rather than the device so the
choice follows the student to every browser they sign in from.

**`NOT NULL DEFAULT false`, the founders' decision that the setting is off by default.** The
server default fills every existing row with `false` in the same statement, so no backfill is
needed and no account reads an unset value.

**Expand-migrate-contract (§30.4).** One added column carrying a server default is
backward-compatible with the application version that precedes it: an older process inserts a
`users` row without naming the column, and the database fills it in.

**Renderable offline.** One `ALTER TABLE`; `alembic upgrade --sql` shows it as it runs.

**Rollback.** The downgrade drops the column. What it discards is each student's choice to
reduce motion beyond what their device asks for — a presentation preference nothing else
depends on — and re-upgrading restores every account to the decided default, `false`, where
the device's own setting still applies.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0063"
down_revision: str | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("reduce_motion", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("users", "reduce_motion")
