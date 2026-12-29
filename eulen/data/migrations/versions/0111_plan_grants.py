"""Expand: a plan staff give an account free, and a card plan staff stop from renewing

Revision ID: 0111
Revises: 0110
Created: 2026-12-28

**Staff can give an account Plus, Pro or Max free, and stop a card plan renewing (§19.7,
§32.153).** `subscription_status` gains `granted`: the plan's own features and limits, with
nobody paying. `plan_grants` keeps each grant, who gave it and why, until when, and how it ended;
an account has at most one open. `plan_renewal_stops` keeps each time staff had Stripe stop a
card plan renewing. `entitlement_transition_reason` gains `granted`, `grant_revoked` and
`grant_expired`.

**`users` gains an index on `lower(email)`.** Staff find an account by its address whatever its
case, and so does naming an institution's admin, which read the whole table until now.

**Expand-only (§30.4).** Four enum labels, two new tables and one index. `ADD VALUE` is allowed in
the migration's transaction because nothing here writes the values. The index is built with the
table locked against writes, which is brief at this table's size.

**Renderable offline.** DDL only.

**Rollback.** The previous version cannot read `subscriptions.status = 'granted'`: every request
that loads such an account fails until the newer image is restored. Revoke every open grant
before rolling back past this revision (`OPERATIONS.md` §8). The downgrade drops both tables, and
with them who was given what and why; export them first. The four labels stay on their types:
Postgres cannot remove one.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0111"
down_revision: str | None = "0110"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE subscription_status ADD VALUE IF NOT EXISTS 'granted'")
    for reason in ("granted", "grant_revoked", "grant_expired"):
        op.execute(f"ALTER TYPE entitlement_transition_reason ADD VALUE IF NOT EXISTS '{reason}'")

    op.create_table(
        "plan_grants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "tier",
            postgresql.ENUM(name="subscription_tier", create_type=False),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("granted_by", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_cause", sa.Text(), nullable=True),
        sa.Column("ended_by", sa.Text(), nullable=True),
        sa.Column("end_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_plan_grants_user_id_users"),
    )
    op.create_index("ix_plan_grants_user_id", "plan_grants", ["user_id"])
    op.create_index(
        "uq_plan_grants_user_id",
        "plan_grants",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index(
        "ix_plan_grants_expires_at",
        "plan_grants",
        ["expires_at"],
        postgresql_where=sa.text("ended_at IS NULL AND expires_at IS NOT NULL"),
    )

    op.create_table(
        "plan_renewal_stops",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("stripe_subscription_id", sa.Text(), nullable=False),
        sa.Column("stopped_by", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_plan_renewal_stops_user_id_users"
        ),
    )
    op.create_index("ix_plan_renewal_stops_user_id", "plan_renewal_stops", ["user_id"])

    op.create_index("ix_users_email_lower", "users", [sa.text("lower(email)")])


def downgrade() -> None:
    op.drop_index("ix_users_email_lower", table_name="users")
    op.drop_index("ix_plan_renewal_stops_user_id", table_name="plan_renewal_stops")
    op.drop_table("plan_renewal_stops")
    op.drop_index("ix_plan_grants_expires_at", table_name="plan_grants")
    op.drop_index("uq_plan_grants_user_id", table_name="plan_grants")
    op.drop_index("ix_plan_grants_user_id", table_name="plan_grants")
    op.drop_table("plan_grants")
