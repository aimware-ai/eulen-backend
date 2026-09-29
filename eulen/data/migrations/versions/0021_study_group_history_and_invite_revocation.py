"""Study-group history, invite revocation, and the indexes the group limits read

Revision ID: 0021
Revises: 0020
Created: 2026-09-29

A4's closure (§16.5, §32.55). **Expand-only** (§30.4): one new table with its own enum
type, one nullable column on an existing table, and three indexes. Nothing rewrites a live
row, and the previous application version runs unchanged against this schema — it never
reads the new table or column, and every row it writes leaves them null or absent.

- **`study_group_events`** — an append-only history of who joined, left or was removed and
  what was shared into a group. A leaving member's `study_group_members` row is deleted,
  because access is decided by that row's presence; without this table the fact that they
  were ever in the group, and who took them out, would be gone with it. No backfill: there
  is no record of past changes to recover, and inventing one would state something nobody
  wrote down.
- **`study_group_invites.revoked_at`** — an owner withdrawing an invite that has not been
  redeemed. Null on every existing row, which is exactly true: none has been revoked.
- **`ix_study_groups_owner_user_id`** and **`ix_study_group_invites_group_id`** — the two
  counts the group limits make (live groups an owner holds; seats a group has spoken for).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENT_KIND = postgresql.ENUM(
    "created",
    "invited",
    "invite_revoked",
    "joined",
    "left",
    "removed",
    "thread_shared",
    "thread_unshared",
    "deleted",
    name="study_group_event_kind",
    create_type=False,
)
GROUP_ROLE = postgresql.ENUM(
    "owner", "contributor", "reader", name="study_group_role", create_type=False
)


def upgrade() -> None:
    EVENT_KIND.create(op.get_bind(), checkfirst=False)

    op.create_table(
        "study_group_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", EVENT_KIND, nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("role", GROUP_ROLE, nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["study_groups.id"], name="fk_study_group_events_group_id_study_groups"
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name="fk_study_group_events_actor_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["subject_user_id"], ["users.id"], name="fk_study_group_events_subject_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_study_group_events_thread_id_threads"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_study_group_events"),
    )
    op.create_index(
        "ix_study_group_events_group_id_created_at",
        "study_group_events",
        ["group_id", "created_at"],
    )
    op.create_index("ix_study_group_events_actor_user_id", "study_group_events", ["actor_user_id"])
    op.create_index(
        "ix_study_group_events_subject_user_id", "study_group_events", ["subject_user_id"]
    )

    op.add_column(
        "study_group_invites",
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_study_group_invites_group_id", "study_group_invites", ["group_id"])
    op.create_index("ix_study_groups_owner_user_id", "study_groups", ["owner_user_id"])


def downgrade() -> None:
    op.drop_index("ix_study_groups_owner_user_id", table_name="study_groups")
    op.drop_index("ix_study_group_invites_group_id", table_name="study_group_invites")
    op.drop_column("study_group_invites", "revoked_at")

    op.drop_index("ix_study_group_events_subject_user_id", table_name="study_group_events")
    op.drop_index("ix_study_group_events_actor_user_id", table_name="study_group_events")
    op.drop_index("ix_study_group_events_group_id_created_at", table_name="study_group_events")
    op.drop_table("study_group_events")
    EVENT_KIND.drop(op.get_bind(), checkfirst=False)
