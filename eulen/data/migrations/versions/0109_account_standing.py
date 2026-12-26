"""Expand: suspend, close and reopen an account

Revision ID: 0109
Revises: 0108
Created: 2026-12-26

**An operator can shut an account out for a breach, and open it again (§5.8, §32.151).**
`users.suspended_at` and `users.closed_at` say how it stands; `account_actions` keeps each act, who
did it, on what evidence, and the reason the person was given.

**Expand-only (§30.4).** Two nullable columns with no default, which Postgres adds without rewriting
the table, and one new table. Nothing older reads them.

**Renderable offline.** Two `ADD COLUMN`s, one `CREATE TABLE` and one index.

**Rollback.** The previous version lets every suspended or closed account back in. The downgrade
also drops the record of who was shut out and why. Export `account_actions` first, or roll forward.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0109"
down_revision: str | None = "0108"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "account_actions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("reason_en", sa.Text(), nullable=True),
        sa.Column("reason_ar", sa.Text(), nullable=True),
        sa.Column("operator", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("emailed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("emails_unanswered", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_account_actions_user_id_users"),
    )
    op.create_index("ix_account_actions_user_id_at", "account_actions", ["user_id", "at"])


def downgrade() -> None:
    op.drop_index("ix_account_actions_user_id_at", table_name="account_actions")
    op.drop_table("account_actions")
    op.drop_column("users", "closed_at")
    op.drop_column("users", "suspended_at")
