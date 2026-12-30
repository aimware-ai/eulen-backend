"""Expand: an action's row no longer has to say what it held

Revision ID: 0113
Revises: 0112
Created: 2026-12-30

**`credit_ledger.estimated_credits` defaults to zero.** It was what an action held before its
work. Nothing has been held since §32.155, and this release stops mapping the column, with the
five others nothing writes (§30.4), so a row it inserts does not name it. The column is not
null and had no default, so that insert would be refused; with the default it rests at zero,
which is what the release before wrote there itself.

**Expand-only (§30.4).** The previous version writes the column on every row and is not
affected by a default it never needs. The contract migration that drops the six columns is the
next release's: the previous version still selects them.

**Renderable offline.** One `ALTER COLUMN ... SET DEFAULT`, rewriting no row.

**Rollback.** The downgrade takes the default away and changes no row. It belongs with a deploy
of the previous image, which writes the column itself.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0113"
down_revision: str | None = "0112"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("credit_ledger", "estimated_credits", server_default=sa.text("0"))


def downgrade() -> None:
    op.alter_column("credit_ledger", "estimated_credits", server_default=None)
