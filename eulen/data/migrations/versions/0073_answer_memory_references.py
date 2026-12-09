"""Expand: record which memory facts an answer drew on

Revision ID: 0073
Revises: 0072
Created: 2026-12-09

**`messages.memory_ids`** — the student's memory facts an answer drew on, by id
(`EULEN_UX_BLUEPRINT.md` §6.6: memory is "referenced inline where relevant"). Written once when
the answer is finished (`eulen/chat/turn.py` `referenced_memories`) and resolved on every read
through `eulen/memory/service.py` `referenced`, so a corrected fact reads as corrected and a
deleted one is no longer named. A `uuid[]` with no foreign key: `user_memories` is another
block's table, and a student's delete there is a real `DELETE` that no answer may hold back.

**Expand-migrate-contract (§30.4).** A new column with a constant default (`'{}'`): Postgres
records the default in the catalogue and rewrites no row, and the application version before
this one neither reads nor writes it.

**Renderable offline.** One `ALTER TABLE ... ADD COLUMN`; `alembic upgrade --sql` shows it.

**Rollback.** The downgrade drops the column, which forgets which facts past answers drew on;
those answers then name none, as answers written before this revision do. Nothing else reads it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0073"
down_revision: str | None = "0072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column(
            "memory_ids",
            postgresql.ARRAY(postgresql.UUID(as_uuid=True)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("messages", "memory_ids")
