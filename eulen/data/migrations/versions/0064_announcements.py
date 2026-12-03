"""Expand: add `announcements` and `announcement_dismissals`

Revision ID: 0064
Revises: 0063
Created: 2026-12-03

**A student's dismissal of an announcement is stored per account** (founder decision D28,
2026-12-03; `eulen-frontend` `docs/design/components/Announcement.md` §Remembering a dismissal):
closed on one device, closed on every device and in every session, indefinitely. The notices
themselves are published and withdrawn by operators on the administrative surface
(`eulen.retention.admin`), in both languages at once.

**`announcements`** is a platform table: the notice's title and optional description in English
and Arabic, who published it and why, and — once withdrawn — when, by whom and why. Two checks
hold the pairs together in the database itself: a description exists in both languages or in
neither (§22.1), and a withdrawal is recorded whole or not at all.

**`announcement_dismissals`** is user-scoped (§4.2): its primary key is `(user_id,
announcement_id)`, so one account closing one notice is one row however many times or from
however many devices it is closed, and `ON CONFLICT DO NOTHING` on that key is what makes the
write idempotent (`retention.announcements.dismiss`). `created_at` is the first close.

**Expand-migrate-contract (§30.4).** Two new tables that nothing older reads or writes, so the
version before this one runs unchanged against the upgraded schema.

**Renderable offline.** Two `CREATE TABLE`s and an index; `alembic upgrade --sql` shows them.

**Rollback.** The downgrade drops both tables. What it discards is every published notice and
every account's record of which it closed; re-upgrading starts with none, so a notice published
again would be shown again to everyone.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0064"
down_revision: str | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "announcements",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("title_en", sa.Text(), nullable=False),
        sa.Column("title_ar", sa.Text(), nullable=False),
        sa.Column("body_en", sa.Text(), nullable=True),
        sa.Column("body_ar", sa.Text(), nullable=True),
        sa.Column("published_by", sa.Text(), nullable=False),
        sa.Column("publication_evidence", sa.Text(), nullable=False),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("withdrawn_by", sa.Text(), nullable=True),
        sa.Column("withdrawal_evidence", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("(body_en IS NULL) = (body_ar IS NULL)", name="body_in_both_languages"),
        sa.CheckConstraint(
            "(withdrawn_at IS NULL) = (withdrawn_by IS NULL) "
            "AND (withdrawn_at IS NULL) = (withdrawal_evidence IS NULL)",
            name="withdrawal_recorded_whole",
        ),
    )
    op.create_table(
        "announcement_dismissals",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("announcement_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("user_id", "announcement_id", name="pk_announcement_dismissals"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_announcement_dismissals_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["announcement_id"],
            ["announcements.id"],
            name="fk_announcement_dismissals_announcement_id_announcements",
        ),
    )
    op.create_index("ix_announcement_dismissals_user_id", "announcement_dismissals", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_announcement_dismissals_user_id", table_name="announcement_dismissals")
    op.drop_table("announcement_dismissals")
    op.drop_table("announcements")
