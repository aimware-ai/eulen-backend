"""Expand: an account remembers when its address was asserted, so an older token cannot undo it

Revision ID: 0105
Revises: 0104
Created: 2026-12-25

The backend keeps `users.email` current from the token each request carries, and a token goes on
naming the address as it was when issued, for the hour it lives. After a change of address, another
device's older token put the previous one back until it renewed.

**`users.email_asserted_at`**, nullable: when the identity provider issued the token `email` was
taken from. An address is taken only from a token issued after it.

**Nothing is backfilled.** Null means not recorded, and any token may then set the address, exactly
as before; the account's next change records it.

**Expand-only (§30.4).** The previous version neither reads nor writes the column. An address it
changes leaves the older time beside it, which refuses nothing that is newer.

**Renderable offline.** One `ADD COLUMN`, rewriting no row.

**Rollback.** The downgrade drops the column and keeps every address.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0105"
down_revision: str | None = "0104"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("email_asserted_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("users", "email_asserted_at")
