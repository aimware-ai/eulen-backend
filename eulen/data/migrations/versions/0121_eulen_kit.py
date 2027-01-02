"""Expand: the Eulen Kit's keys and requests, and what marks its conversations

Revision ID: 0121
Revises: 0120
Created: 2027-01-02

**Two new tables and five columns** (§16.7). `kit_keys` holds a key's hash and last four
characters, never the key. `kit_requests` holds what each request was and how it ended, never its
content. `threads.kit_key_id` is what keeps a conversation another program held out of the app, and
`threads.kit_knows_me` is whether it may draw on its owner. `turn_requests.instructions` and
`.reasoning_level` are what the caller asked of one answer. `attachments.kit_key_id` is the key that
brought a file: that key's own, and no file of the app's.

**One row for a file's bytes, once in the app and once for each key.** So the unique index on
`(owner_user_id, sha256)` is built again over the app's own files, under the same name, and a second
one holds each key to one.

**The locks.** Each `ADD COLUMN` and the foreign key take a strong lock on `threads`,
`turn_requests` and `attachments`, kept until the migration commits. Every column is null or has a
constant default, so nothing is rewritten.
The foreign keys onto `kit_keys` are added unvalidated and then validated, and every row passes at
once, because the columns they check are new and null. The indexes over those columns are partial,
so building one reads the table once and writes nothing. The one that is built again is as large as
it was, and nobody can add a file while it is. After `LOCK_TIMEOUT` the migration gives up and fails
the deploy, changing nothing.

**Expand-only (§30.4).** The previous version neither reads nor writes any of it. It would show a
Kit conversation as an ordinary one, so the Kit is not turned on (`KIT_ENABLED`) until the version
that reads the column runs everywhere. **Going back to the previous version leaves this schema in
place, and that version can still erase an account**: it deletes the conversations, runs and
sessions without knowing that `kit_requests` names them, so each of those foreign keys says what
becomes of the request (`ON DELETE`): it goes with its conversation, and forgets anything else. What
the previous version then leaves behind is the account's rows in `kit_keys` (`OPERATIONS.md`).

The downgrade drops everything here: the keys stop working, and the conversations and files they
brought stay, as ordinary ones. It fails, changing nothing, while one account holds the same bytes
twice, through a key and otherwise: the older index has no place for the second.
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
POINTERS = (
    "previous_request_id",
    "thread_id",
    "message_id",
    "turn_request_id",
    "deep_research_run_id",
    "council_session_id",
)
"""What a request may name that is deleted with an account."""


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

    op.add_column("attachments", sa.Column("kit_key_id", UUID, nullable=True))
    op.execute(
        "ALTER TABLE attachments ADD CONSTRAINT fk_attachments_kit_key_id_kit_keys "
        "FOREIGN KEY (kit_key_id) REFERENCES kit_keys (id) NOT VALID"
    )
    op.execute("ALTER TABLE attachments VALIDATE CONSTRAINT fk_attachments_kit_key_id_kit_keys")
    op.drop_index("uq_attachments_owner_user_id_sha256", table_name="attachments")
    op.create_index(
        "uq_attachments_owner_user_id_sha256",
        "attachments",
        ["owner_user_id", "sha256"],
        unique=True,
        postgresql_where=sa.text("kit_key_id IS NULL"),
    )
    op.create_index(
        "uq_attachments_kit_key_id_sha256",
        "attachments",
        ["kit_key_id", "sha256"],
        unique=True,
        postgresql_where=sa.text("kit_key_id IS NOT NULL"),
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
        sa.Column("request_seal", sa.LargeBinary(), nullable=True),
        sa.Column("previous_request_id", UUID, nullable=True),
        sa.Column("thread_id", UUID, nullable=True),
        sa.Column("message_id", UUID, nullable=True),
        sa.Column("turn_request_id", UUID, nullable=True),
        sa.Column("deep_research_run_id", UUID, nullable=True),
        sa.Column("council_session_id", UUID, nullable=True),
        sa.Column("reservation_id", UUID, nullable=True),
        sa.Column("sent_tokens", sa.Integer(), nullable=True),
        sa.Column("answer_tokens", sa.Integer(), nullable=True),
        sa.Column("thought_tokens", sa.Integer(), nullable=True),
        sa.Column("cut_at", sa.Integer(), nullable=True),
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
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"],
            ["threads.id"],
            name="fk_kit_requests_thread_id_threads",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["messages.id"],
            name="fk_kit_requests_message_id_messages",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["turn_request_id"],
            ["turn_requests.id"],
            name="fk_kit_requests_turn_request_id_turn_requests",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["deep_research_run_id"],
            ["deep_research_runs.id"],
            name="fk_kit_requests_deep_research_run_id_deep_research_runs",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["council_session_id"],
            ["council_sessions.id"],
            name="fk_kit_requests_council_session_id_council_sessions",
            ondelete="SET NULL",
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
    # Deleting a row another table names makes Postgres look for who names it, once for each row
    # deleted (0106): an erasure deletes many of all six.
    for column in POINTERS:
        op.create_index(
            f"ix_kit_requests_{column}",
            "kit_requests",
            [column],
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )


def downgrade() -> None:
    op.drop_table("kit_requests")
    op.drop_index("uq_attachments_kit_key_id_sha256", table_name="attachments")
    op.drop_index("uq_attachments_owner_user_id_sha256", table_name="attachments")
    op.create_index(
        "uq_attachments_owner_user_id_sha256",
        "attachments",
        ["owner_user_id", "sha256"],
        unique=True,
        postgresql_where=sa.text("sha256 IS NOT NULL"),
    )
    op.drop_constraint("fk_attachments_kit_key_id_kit_keys", "attachments", type_="foreignkey")
    op.drop_column("attachments", "kit_key_id")
    op.drop_column("turn_requests", "reasoning_level")
    op.drop_column("turn_requests", "instructions")
    op.drop_index("ix_threads_kit_key_id", table_name="threads")
    op.drop_constraint("fk_threads_kit_key_id_kit_keys", "threads", type_="foreignkey")
    op.drop_column("threads", "kit_knows_me")
    op.drop_column("threads", "kit_key_id")
    op.drop_table("kit_keys")
