"""Mark a remembered fact as standing, and record which model embedded it

Revision ID: 0022
Revises: 0021
Created: 2026-10-03

**Two columns, expand-only** (§30.4). Nothing rewrites a live row, and the previous
application version runs unchanged against this schema: it never reads either column, and it
inserts `user_memories` without them, which the server default and null cover.

- **`user_memories.standing`** — whether the fact says how the student wants every answer
  shaped. A standing fact is always included in a turn's memory, up to a limit, instead of
  competing in the ranked selection (§11.5, B6): a student's standing preferences are almost
  never retrievable by relevance once a store has grown, so a ranking-only selection dropped
  exactly the facts that apply to every answer. `false` on every existing row, which is how
  every existing row has always been treated.
- **`user_memories.embedding_model`** — the model that produced `embedding`. Two vectors of the
  same dimension from two models are not interchangeable (§32.14), and the column held a
  vector with nothing saying whose. Retrieval uses a row's vector only when it was made by the
  model that embedded the turn's query, so an embedding-model change degrades a fact to its
  keyword and recency arms (§11.6) until it is re-embedded, instead of ranking it by a
  meaningless cosine.

**No backfill of `embedding_model`.** Which model produced an existing vector was never
recorded, and a deployment's configuration at the time it was written is not something this
migration can know. Null is the honest value: such a row ranks without its vector until the
re-embedding job (`eulen.knowledge.reembed.reembed_memories`) gives it one from the configured
model.

The rollback drops both. A standing mark written while the column existed is lost and the
fact competes in the ranked selection again; a recorded model is lost and the vector is once
more of unknown provenance — both are exactly the state before this migration.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user_memories",
        sa.Column("standing", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("user_memories", sa.Column("embedding_model", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_memories", "embedding_model")
    op.drop_column("user_memories", "standing")
