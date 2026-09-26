"""The turn queue, Steer and Stop, and departure snapshots

Revision ID: 0017
Revises: 0016
Created: 2026-09-26

**Expand-only** (§30.4). One new table with three new enum types, four nullable columns
and one boolean with a server default on existing tables. Nothing rewrites a live row.

- **`turn_requests`** — §7.9's queue, and the durable record of every submission. A
  queued message lives here, invisible to the model, until its turn starts; starting it
  writes the `messages` rows and opens the generation. At most one request per thread is
  `running`, enforced by the partial unique index `uq_turn_requests_running` rather than
  by the application alone.
- **`generations.interrupted_by_user_id`** — who stopped or steered a generation.
- **`threads.snapshot_of_thread_id` / `snapshot_at`** and **`messages.copied_from_message_id`**
  — §16.5.1's departure snapshot: a participant who loses access to a shared thread they
  took part in keeps an exact private copy of it as of that instant.
- **`study_groups.members_may_steer_others`** — the owner's setting, `false` by default.

The previous application version runs unchanged against this schema: it never reads the
new table or columns, the booleans default to what it already did, and nulls describe
every existing row correctly — no existing thread is a snapshot and no existing message
a copy.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TURN_REQUEST_KIND = postgresql.ENUM(
    "send", "edit", "regenerate", name="turn_request_kind", create_type=False
)
TURN_REQUEST_MODE = postgresql.ENUM("queue", "steer", name="turn_request_mode", create_type=False)
TURN_REQUEST_STATUS = postgresql.ENUM(
    "pending",
    "running",
    "done",
    "withdrawn",
    "refused",
    name="turn_request_status",
    create_type=False,
)
_ENUMS = (TURN_REQUEST_KIND, TURN_REQUEST_MODE, TURN_REQUEST_STATUS)


def upgrade() -> None:
    bind = op.get_bind()
    for enum in _ENUMS:
        enum.create(bind, checkfirst=False)

    op.create_table(
        "turn_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("author_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", TURN_REQUEST_KIND, nullable=False),
        sa.Column("mode", TURN_REQUEST_MODE, nullable=False),
        sa.Column("status", TURN_REQUEST_STATUS, nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source_message_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("parent_message_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("scope", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("skill_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("generation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("refusal", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_turn_requests_thread_id_threads"
        ),
        sa.ForeignKeyConstraint(
            ["author_user_id"], ["users.id"], name="fk_turn_requests_author_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["generation_id"],
            ["generations.id"],
            name="fk_turn_requests_generation_id_generations",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_turn_requests"),
        sa.UniqueConstraint("generation_id", name="uq_turn_requests_generation_id"),
        sa.UniqueConstraint(
            "author_user_id",
            "idempotency_key",
            name="uq_turn_requests_author_user_id_idempotency_key",
        ),
    )
    op.create_index(
        "ix_turn_requests_thread_id_status_created_at",
        "turn_requests",
        ["thread_id", "status", "created_at"],
    )
    op.create_index(
        "uq_turn_requests_running",
        "turn_requests",
        ["thread_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )

    op.add_column(
        "generations",
        sa.Column("interrupted_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_generations_interrupted_by_user_id_users",
        "generations",
        "users",
        ["interrupted_by_user_id"],
        ["id"],
    )
    op.add_column(
        "threads",
        sa.Column("snapshot_of_thread_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column("threads", sa.Column("snapshot_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "messages",
        sa.Column("copied_from_message_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "study_groups",
        sa.Column(
            "members_may_steer_others",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("study_groups", "members_may_steer_others")
    op.drop_column("messages", "copied_from_message_id")
    op.drop_column("threads", "snapshot_at")
    op.drop_column("threads", "snapshot_of_thread_id")
    op.drop_constraint(
        "fk_generations_interrupted_by_user_id_users", "generations", type_="foreignkey"
    )
    op.drop_column("generations", "interrupted_by_user_id")

    op.drop_index("uq_turn_requests_running", table_name="turn_requests")
    op.drop_index("ix_turn_requests_thread_id_status_created_at", table_name="turn_requests")
    op.drop_table("turn_requests")
    bind = op.get_bind()
    for enum in reversed(_ENUMS):
        enum.drop(bind, checkfirst=False)
