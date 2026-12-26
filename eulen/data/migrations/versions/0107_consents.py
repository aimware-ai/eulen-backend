"""Expand: `consents`, what each account agreed to

Revision ID: 0107
Revises: 0106
Created: 2026-12-26

**Consent is recorded (§5.7, §32.149).** One row per account and version of the Terms and the
Privacy Policy: the four things agreed to, the version, the language it was shown in and when. Rows
are added and never updated. The check holds each statement true, because a row is written only when
all four were made.

**Expand-only (§30.4).** A new table nothing older reads. No account is given a row: nobody who
signed up before this was asked, so each is asked the next time it is used.

**Renderable offline.** One `CREATE TABLE` and one index, reusing the `user_language` type.

**Rollback.** The downgrade drops the table, and with it the only record of who agreed to what.
Export it first, or roll forward instead.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0107"
down_revision: str | None = "0106"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

USER_LANGUAGE = postgresql.ENUM("en", "ar", name="user_language", create_type=False)
"""The type migration 0002 created for `users.preferred_language`."""


def upgrade() -> None:
    op.create_table(
        "consents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.Date(), nullable=False),
        sa.Column("language", USER_LANGUAGE, nullable=False),
        sa.Column("terms", sa.Boolean(), nullable=False),
        sa.Column("privacy_policy", sa.Boolean(), nullable=False),
        sa.Column("processing_abroad", sa.Boolean(), nullable=False),
        sa.Column("adult", sa.Boolean(), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "terms AND privacy_policy AND processing_abroad AND adult",
            name="ck_consents_all_given",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_consents_user_id_users"),
        sa.UniqueConstraint("user_id", "version", name="uq_consents_user_id_version"),
    )
    op.create_index("ix_consents_user_id", "consents", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_consents_user_id", table_name="consents")
    op.drop_table("consents")
