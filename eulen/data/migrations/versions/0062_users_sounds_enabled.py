"""Expand: add `users.sounds_enabled`

Revision ID: 0062
Revises: 0061
Created: 2026-11-29

**Whether the client plays its interface sounds, stored per account** (founder decision D4,
2026-11-21). The server never plays anything and reads the column nowhere but the account body
(`GET /v1/me`); `PATCH /v1/me/preferences` sets it. Stored on the account rather than the device
so the choice follows the student to every browser they sign in from.

**`NOT NULL DEFAULT true`, the founders' decision that sound is on by default.** The server
default fills every existing row with `true` in the same statement, so no backfill is needed and
no account reads an unset value.

**Expand-migrate-contract (§30.4).** One added column carrying a server default is
backward-compatible with the application version that precedes it: an older process inserts a
`users` row without naming the column, and the database fills it in.

**Renderable offline.** One `ALTER TABLE`; `alembic upgrade --sql` shows it as it runs.

**Rollback.** The downgrade drops the column. What it discards is each student's choice of
whether sounds play — a presentation preference nothing else depends on — and re-upgrading
restores every account to the decided default, `true`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0062"
down_revision: str | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("sounds_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("users", "sounds_enabled")
