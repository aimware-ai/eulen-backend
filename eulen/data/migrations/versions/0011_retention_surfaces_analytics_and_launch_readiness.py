"""Retention surfaces, analytics & launch readiness

Revision ID: 0011
Revises: 0010
Created: 2026-09-06

Phase 12's five tables: `notifications`, `notification_preferences`, `daily_activity`,
`recaps` (§17) and `account_exports` (§25.4).

**`outbound_events` is deliberately absent.** Migration 0002 created it in full — §23.3's
schema has not changed, and Phase 12 adds the *sender*, which is code rather than columns.
An outbox written before its sender existed and delivered once the sender arrived is the
whole point of the split Phase 3 recorded.

**The `activity` dimension needs no migration at all, and that is a property of the design
rather than an oversight** (§32.72). §18.9 Group D spend has no student, no metered action
and no bucket, so it never reaches `credit_ledger`; the dimension lives only on the
Tinybird stream. `generations.purpose` and the `model_purpose` Postgres enum are
untouched, because a Group D activity creates no generation row to hang one from.

**Expand-only, as every migration here is** (§30.4). Five new tables and three new enum
types; nothing existing is altered, so the previous application version runs unchanged
against this schema and a rollback needs no down-migration against live data.

**`daily_activity` has a composite primary key and no surrogate id**, unlike every other
table in this schema. The roll is keyed by `(user_id, local_day)` by definition — §17.2's
"a per-user daily activity roll" — and the upsert that makes it idempotent under
concurrent turns conflicts on exactly that pair. A surrogate key would need a separate
unique constraint saying the same thing twice.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


NOTIFICATION_CATEGORY = postgresql.ENUM(
    "streak_milestone",
    "agent_task_result",
    "council_ready",
    "weekly_recap",
    "usage_window",
    "billing",
    name="notification_category",
    create_type=False,
)
"""§17.4's closed vocabulary.

**Six members, and the absent seventh is the mechanism.** §17.2 requires that no
notification is emitted on a streak break, "enforced by the notification category enum
simply not containing one" — so there is no `streak_broken` here, and adding one would be
a migration somebody has to write and defend.
"""

NOTIFICATION_CHANNEL = postgresql.ENUM(
    "in_app",
    "email",
    name="notification_channel",
    create_type=False,
)
"""§32.56's transports at MVP. Native push adds a member; the schema is unchanged."""

ACCOUNT_EXPORT_STATUS = postgresql.ENUM(
    "requested",
    "running",
    "ready",
    "failed",
    name="account_export_status",
    create_type=False,
)
"""§25.4's four states. `requested` exists because the audit row is written **before** the
export runs, so an abandoned one rests there permanently — which is the trace the control
is for."""


def upgrade() -> None:
    bind = op.get_bind()
    for enum in (NOTIFICATION_CATEGORY, NOTIFICATION_CHANNEL, ACCOUNT_EXPORT_STATUS):
        enum.create(bind, checkfirst=False)

    op.create_table(
        "notifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("category", NOTIFICATION_CATEGORY, nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("emailed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_notifications_user_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_notifications"),
    )
    op.create_index("ix_notifications_user_id", "notifications", ["user_id"])
    op.create_index(
        "ix_notifications_user_id_created_at", "notifications", ["user_id", "created_at"]
    )

    op.create_table(
        "notification_preferences",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("category", NOTIFICATION_CATEGORY, nullable=False),
        sa.Column("channel", NOTIFICATION_CHANNEL, nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_notification_preferences_user_id_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_notification_preferences"),
        # What makes §17.4's toggle an upsert rather than a read-then-write: a student
        # flipping the same switch twice writes one row instead of racing itself.
        sa.UniqueConstraint(
            "user_id",
            "category",
            "channel",
            name="uq_notification_preferences_user_id_category_channel",
        ),
    )
    op.create_index("ix_notification_preferences_user_id", "notification_preferences", ["user_id"])

    op.create_table(
        "daily_activity",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("local_day", sa.Date(), nullable=False),
        sa.Column("turns", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("timezone", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_daily_activity_user_id_users"),
        sa.PrimaryKeyConstraint("user_id", "local_day", name="pk_daily_activity"),
    )
    op.create_index("ix_daily_activity_user_id", "daily_activity", ["user_id"])

    op.create_table(
        "recaps",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("week_start", sa.Date(), nullable=False),
        sa.Column("facts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("shareable", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_recaps_user_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_recaps"),
        # §24.3's at-least-once execution, made safe: a retried weekly sweep cannot
        # produce a second recap — or a second notification — for the same seven days.
        sa.UniqueConstraint("user_id", "week_start", name="uq_recaps_user_id_week_start"),
    )
    op.create_index("ix_recaps_user_id", "recaps", ["user_id"])

    op.create_table(
        "account_exports",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "status", ACCOUNT_EXPORT_STATUS, server_default=sa.text("'requested'"), nullable=False
        ),
        sa.Column("subject_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=True),
        sa.Column("error_reason", sa.Text(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_account_exports"),
        # No foreign key to `users`, and no `user_id` column. `subject_user_id` means
        # "this row is *about* that student" rather than "this row is that student's
        # data" — §4.2's convention is the second, and a table that cannot honour it must
        # not appear to.
    )
    op.create_index(
        "ix_account_exports_subject_user_id_created_at",
        "account_exports",
        ["subject_user_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_account_exports_subject_user_id_created_at", table_name="account_exports")
    op.drop_table("account_exports")

    op.drop_index("ix_recaps_user_id", table_name="recaps")
    op.drop_table("recaps")

    op.drop_index("ix_daily_activity_user_id", table_name="daily_activity")
    op.drop_table("daily_activity")

    op.drop_index("ix_notification_preferences_user_id", table_name="notification_preferences")
    op.drop_table("notification_preferences")

    op.drop_index("ix_notifications_user_id_created_at", table_name="notifications")
    op.drop_index("ix_notifications_user_id", table_name="notifications")
    op.drop_table("notifications")

    bind = op.get_bind()
    for enum in (ACCOUNT_EXPORT_STATUS, NOTIFICATION_CHANNEL, NOTIFICATION_CATEGORY):
        enum.drop(bind, checkfirst=False)
