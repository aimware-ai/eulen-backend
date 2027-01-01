"""Expand: the Eulen Kit's keys and requests, and what marks its conversations

Revision ID: 0121
Revises: 0120
Created: 2027-01-02

**Two new tables and six columns** (§16.7). `kit_keys` holds a key's hash and last four
characters, never the key. `kit_requests` holds what each request was and how it ended, never its
content. `threads.kit_key_id` is what keeps a conversation another program held out of the app, and
`threads.kit_knows_me` is whether it may draw on its owner. `turn_requests.instructions` and
`.reasoning_level` are what the caller asked of one answer. `attachments.from_kit` marks a file only
a program brought.

**The locks.** Each `ADD COLUMN` and the foreign key take a strong lock on `threads`,
`turn_requests` and `attachments`, kept until the migration commits. Every column is null or has a
constant default, so nothing is rewritten.
The foreign key is added unvalidated and then validated, and every row passes at once, because the
column it checks is new and null. The index on `threads` is partial over the same null column, so
building it reads the table once and writes nothing. After `LOCK_TIMEOUT` the migration gives up and
fails the deploy, changing nothing.

**Expand-only (§30.4).** The previous version neither reads nor writes any of it. It would show a
Kit conversation as an ordinary one, so the Kit is not turned on (`KIT_ENABLED`) until the version
that reads the column runs everywhere. The downgrade drops everything here: the keys stop working,
and the conversations they opened stay, as ordinary ones.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0121"
down_revision: str | None = "0120"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"
"""How long the migration waits for each lock, and so how long requests can stand behind it."""

UUID = postgresql.UUID(as_uuid=True)
INSTANT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.execute(f"SELECT set_config('lock_timeout', '{LOCK_TIMEOUT}', true)")
    op.create_table(
        "kit_keys",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("secret_hash", sa.LargeBinary(), nullable=False),
        sa.Column("last_four", sa.Text(), nullable=False),
        sa.Column("knows_me", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("expires_at", INSTANT, nullable=True),
        sa.Column("last_used_at", INSTANT, nullable=True),
        sa.Column("revoked_at", INSTANT, nullable=True),
        sa.Column("created_at", INSTANT, server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_kit_keys"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_kit_keys_user_id_users"),
        sa.UniqueConstraint("secret_hash", name="uq_kit_keys_secret_hash"),
    )
    op.create_index("ix_kit_keys_user_id", "kit_keys", ["user_id"])

    op.add_column("threads", sa.Column("kit_key_id", UUID, nullable=True))
    op.add_column("threads", sa.Column("kit_knows_me", sa.Boolean(), nullable=True))
    op.execute(
        "ALTER TABLE threads ADD CONSTRAINT fk_threads_kit_key_id_kit_keys "
        "FOREIGN KEY (kit_key_id) REFERENCES kit_keys (id) NOT VALID"
    )
    op.execute("ALTER TABLE threads VALIDATE CONSTRAINT fk_threads_kit_key_id_kit_keys")
    op.create_index(
        "ix_threads_kit_key_id",
        "threads",
        ["kit_key_id"],
        postgresql_where=sa.text("kit_key_id IS NOT NULL"),
    )
    op.add_column("turn_requests", sa.Column("instructions", sa.Text(), nullable=True))
    op.add_column("turn_requests", sa.Column("reasoning_level", sa.Text(), nullable=True))

    op.add_column(
        "attachments",
        sa.Column("from_kit", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )

    op.create_table(
        "kit_requests",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("kit_key_id", UUID, nullable=False),
        sa.Column("experience", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'running'"), nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column("background", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("previous_request_id", UUID, nullable=True),
        sa.Column("thread_id", UUID, nullable=True),
        sa.Column("message_id", UUID, nullable=True),
        sa.Column("turn_request_id", UUID, nullable=True),
        sa.Column("deep_research_run_id", UUID, nullable=True),
        sa.Column("council_session_id", UUID, nullable=True),
        sa.Column("reservation_id", UUID, nullable=True),
        sa.Column("finished_at", INSTANT, nullable=True),
        sa.Column("created_at", INSTANT, server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_kit_requests"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_kit_requests_user_id_users"),
        sa.ForeignKeyConstraint(
            ["kit_key_id"], ["kit_keys.id"], name="fk_kit_requests_kit_key_id_kit_keys"
        ),
        sa.ForeignKeyConstraint(
            ["previous_request_id"],
            ["kit_requests.id"],
            name="fk_kit_requests_previous_request_id_kit_requests",
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_kit_requests_thread_id_threads"
        ),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_kit_requests_message_id_messages"
        ),
        sa.ForeignKeyConstraint(
            ["turn_request_id"],
            ["turn_requests.id"],
            name="fk_kit_requests_turn_request_id_turn_requests",
        ),
        sa.ForeignKeyConstraint(
            ["deep_research_run_id"],
            ["deep_research_runs.id"],
            name="fk_kit_requests_deep_research_run_id_deep_research_runs",
        ),
        sa.ForeignKeyConstraint(
            ["council_session_id"],
            ["council_sessions.id"],
            name="fk_kit_requests_council_session_id_council_sessions",
        ),
        sa.UniqueConstraint(
            "kit_key_id", "idempotency_key", name="uq_kit_requests_kit_key_id_idempotency_key"
        ),
        sa.CheckConstraint(
            "num_nonnulls(turn_request_id, deep_research_run_id, council_session_id) <= 1",
            name=op.f("ck_kit_requests_one_piece_of_work"),
        ),
    )
    op.create_index("ix_kit_requests_user_id", "kit_requests", ["user_id"])
    op.create_index("ix_kit_requests_user_id_created_at", "kit_requests", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_table("kit_requests")
    op.drop_column("attachments", "from_kit")
    op.drop_column("turn_requests", "reasoning_level")
    op.drop_column("turn_requests", "instructions")
    op.drop_index("ix_threads_kit_key_id", table_name="threads")
    op.drop_constraint("fk_threads_kit_key_id_kit_keys", "threads", type_="foreignkey")
    op.drop_column("threads", "kit_knows_me")
    op.drop_column("threads", "kit_key_id")
    op.drop_table("kit_keys")
