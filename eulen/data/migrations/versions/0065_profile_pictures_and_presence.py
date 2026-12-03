"""Expand: `profile_pictures`, `picture_moderations` and the `users` columns they and presence need

Revision ID: 0065
Revises: 0064
Created: 2026-12-03

**Profile pictures and presence (§16.6).** A student's picture is shown wherever the people they
share a study group with see them, and so is whether they are online, away, busy or offline.

**`profile_pictures`** is user-scoped (§4.2): at most one picture per account and source — the
student's own upload and the picture their identity provider supplied at sign-in — held unique on
`(user_id, source)`. The bytes are not here: each picture is re-encoded into fixed sizes and stored
under `pic/` in object storage, named by the row's id (`accounts.pictures`).

**`users.presence_mode`** is how the student's presence is shown (`automatic`, `busy`,
`invisible`), `NOT NULL DEFAULT 'automatic'`, so every existing account reads the automatic mode the
moment the column exists. **`users.provider_picture_digest`** records which provider picture address
was last ingested, so a later sign-in offering a different one fetches it again, and
**`users.provider_picture_removed_at`** records that the student removed the provider's picture,
which is never fetched again for them. Both are nullable and empty for every existing account.

**`picture_moderations`** is user-scoped: one row per operator act on an account's picture — a
removal, a suspension, a restoration — with the operator and the evidence they relied on.
**`users.picture_suspended_at`** is set while an operator has suspended the account's ability to
set a picture; nullable and empty for every existing account.

**Expand-migrate-contract (§30.4).** Two new tables nothing older reads, and four added columns that
are nullable or carry a server default: the version before this one inserts `users` rows without
naming them and runs unchanged against the upgraded schema.

**Renderable offline.** Three `CREATE TYPE`s, two `CREATE TABLE`s with their indexes, and four
`ALTER TABLE`s; `alembic upgrade --sql` shows them.

**Rollback.** The downgrade drops the tables, the columns and the three types. What it discards is
every account's record of its pictures, the moderation record and any suspension, and its chosen
presence mode; the objects under `pic/` are
left in the bucket, unreferenced, and re-upgrading starts with no pictures and every account in the
automatic mode, so a student who had chosen to appear offline would appear online again until they
chose it once more. That last consequence is the reason to prefer rolling forward.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0065"
down_revision: str | None = "0064"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PRESENCE_MODE = postgresql.ENUM(
    "automatic", "busy", "invisible", name="presence_mode", create_type=False
)
PICTURE_SOURCE = postgresql.ENUM("upload", "provider", name="picture_source", create_type=False)
MODERATION_ACTION = postgresql.ENUM(
    "removed", "suspended", "restored", name="picture_moderation_action", create_type=False
)


def upgrade() -> None:
    bind = op.get_bind()
    PRESENCE_MODE.create(bind, checkfirst=False)
    PICTURE_SOURCE.create(bind, checkfirst=False)
    MODERATION_ACTION.create(bind, checkfirst=False)

    op.add_column(
        "users",
        sa.Column(
            "presence_mode",
            PRESENCE_MODE,
            server_default=sa.text("'automatic'"),
            nullable=False,
        ),
    )
    op.add_column("users", sa.Column("provider_picture_digest", sa.Text(), nullable=True))
    op.add_column(
        "users",
        sa.Column("provider_picture_removed_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "profile_pictures",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source", PICTURE_SOURCE, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_profile_pictures_user_id_users"
        ),
        sa.UniqueConstraint("user_id", "source", name="uq_profile_pictures_user_id_source"),
    )
    op.create_index("ix_profile_pictures_user_id", "profile_pictures", ["user_id"])

    op.add_column(
        "users", sa.Column("picture_suspended_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_table(
        "picture_moderations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action", MODERATION_ACTION, nullable=False),
        sa.Column("operator", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_picture_moderations_user_id_users"
        ),
    )
    op.create_index("ix_picture_moderations_user_id", "picture_moderations", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_picture_moderations_user_id", table_name="picture_moderations")
    op.drop_table("picture_moderations")
    op.drop_column("users", "picture_suspended_at")
    op.drop_index("ix_profile_pictures_user_id", table_name="profile_pictures")
    op.drop_table("profile_pictures")
    op.drop_column("users", "provider_picture_removed_at")
    op.drop_column("users", "provider_picture_digest")
    op.drop_column("users", "presence_mode")
    bind = op.get_bind()
    MODERATION_ACTION.drop(bind, checkfirst=False)
    PICTURE_SOURCE.drop(bind, checkfirst=False)
    PRESENCE_MODE.drop(bind, checkfirst=False)
