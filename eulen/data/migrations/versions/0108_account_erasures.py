"""Expand: `account_erasures`, the record of each account erased

Revision ID: 0108
Revises: 0107
Created: 2026-12-26

**An account can be erased on request (§4.6, §32.150).** One row per run of the operator's
tool: who, why, how many rows went from each table, and the stored objects and Redis keys still
to delete.

**Expand-only (§30.4).** A new table nothing older reads.

**Renderable offline.** One `CREATE TABLE` and one index.

**Rollback.** The downgrade drops the table, and with it the proof that requests were answered and
the list of anything still to delete. Export it first, or roll forward instead.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0108"
down_revision: str | None = "0107"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "account_erasures",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("subject_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("operator", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("rows", postgresql.JSONB(), nullable=False),
        sa.Column("pending_objects", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("pending_keys", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_account_erasures_subject_user_id", "account_erasures", ["subject_user_id"])


def downgrade() -> None:
    op.drop_index("ix_account_erasures_subject_user_id", table_name="account_erasures")
    op.drop_table("account_erasures")
