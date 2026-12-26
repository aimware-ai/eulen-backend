"""Expand: notices emailed to every account before a change

Revision ID: 0110
Revises: 0109
Created: 2026-12-26

**Every account can be told of a change at least 30 days before it (§17.6, §32.152).**
`account_notices` keeps what was said, and `account_notice_deliveries` who was sent it and when,
which is what lets a run stop, continue and never email anybody twice.

**Expand-only (§30.4).** Two new tables, which nothing older reads.

**Renderable offline.** Two `CREATE TABLE`s and one index.

**Rollback.** The downgrade drops the record of who was told. A notice under way would then start
again from the beginning, so finish it or export both tables first.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0110"
down_revision: str | None = "0109"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "account_notices",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("effective_on", sa.Date(), nullable=False),
        sa.Column("subject_en", sa.Text(), nullable=False),
        sa.Column("subject_ar", sa.Text(), nullable=False),
        sa.Column("body_en", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("body_ar", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("operator", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_account_notices"),
        sa.UniqueConstraint("key", name="uq_account_notices_key"),
    )
    op.create_table(
        "account_notice_deliveries",
        sa.Column("notice_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("by_hand_operator", sa.Text(), nullable=True),
        sa.Column("by_hand_evidence", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("notice_id", "user_id", name="pk_account_notice_deliveries"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_account_notice_deliveries_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["notice_id"],
            ["account_notices.id"],
            name="fk_account_notice_deliveries_notice_id_account_notices",
        ),
    )
    op.create_index(
        "ix_account_notice_deliveries_user_id", "account_notice_deliveries", ["user_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_account_notice_deliveries_user_id", table_name="account_notice_deliveries")
    op.drop_table("account_notice_deliveries")
    op.drop_table("account_notices")
