"""The conversation DAG, generations, and the contextual memory layer

Revision ID: 0005
Revises: 0004
Created: 2026-08-26

§4.2's `chat` domain as far as Phase 6 owns it, plus §11.2's single memory table.

**Creation order is a dependency order.** `threads` before `messages` (which references
it and itself), `messages` before `generations`. `user_memories` stands alone apart from
its owner.

**The self-referential foreign key on `messages.parent_message_id` is what makes §7.1's
DAG a DAG.** It is nullable because a thread's root answers to nothing, and it is not
`ON DELETE CASCADE` because nothing in this schema deletes a message — §7.4's delete sets
`deleted_at` and the row stays (§4.6). A cascade would be a mechanism for an operation
the product does not have.

**`user_memories.embedding` is the first `vector` column in the schema.** Migration 0001
created the extension precisely so this could be an ordinary column rather than a
deployment prerequisite, and the dimensionality is fixed at 1024 — see
`EMBEDDING_DIMENSIONS` in `eulen/memory/models.py` for why that number and not another.

**Every enum type is created once, before any table uses it**, and dropped explicitly in
`downgrade`, for the reasons migrations 0002 and 0003 record: an inline `sa.Enum(...)`
emits `CREATE TYPE` on every use, and a downgrade that leaves a type behind succeeds
quietly and breaks the *next* upgrade — the run an operator does under pressure.

**`messages.memory_extracted_at` is a column rather than a table**, and that is the whole
of §11.3's "idempotent per `source_turn_id`". The lifecycle job claims a turn by setting
it in the same statement that tests it, so an at-least-once retry (§24.3) finds nothing
to claim. A NOOP outcome is then remembered as decisively as an ADD, which matters
because a NOOP is the cheapest result and would otherwise re-run forever.

Expand-migrate-contract (§30.4): this migration only creates, so it is trivially
backward-compatible with the application version that precedes it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

EMBEDDING_DIMENSIONS = 1024
"""The dimensionality of `user_memories.embedding` (§11.2's `vector(N)`, §32.14).

**Written out rather than imported from `eulen/memory/models.py`, deliberately.** A
migration describes the schema as it was on the day it ran, and importing an application
constant would let a future edit silently change what an old migration means — the value
here has to be the one this migration actually created. It is also what keeps
`eulen/data/` free of any functional-area import (§1's one-way dependency rule), which
the `layers` contract in `pyproject.toml` holds against the tree, migrations included (D8).

`tests/eulen/data/test_migrations.py` asserts the two agree, so a change to one without
the other fails rather than drifting.
"""

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MESSAGE_ROLE = postgresql.ENUM(
    "user", "assistant", "tool", "system_note", name="message_role", create_type=False
)
GENERATION_STATUS = postgresql.ENUM(
    "queued",
    "streaming",
    "complete",
    "failed",
    "cancelled",
    name="generation_status",
    create_type=False,
)
MODEL_PURPOSE = postgresql.ENUM(
    "chat",
    "router",
    "deep_research_plan",
    "deep_research_synthesis",
    "council_take",
    "council_review",
    "council_synthesis",
    "memory_lifecycle",
    "compaction",
    "title",
    "agent_task",
    "skill_suggestion",
    name="model_purpose",
    create_type=False,
)
"""§9.4's closed enum, in full.

All twelve, including the nine no phase emits yet. §9.4 declares the enum closed and
`eulen/accounts/ledger.py` already carries every member for the reason §25.2 gives: a
purpose added later leaves every earlier row unclassifiable. A type that grows one value
per phase would mean an `ALTER TYPE` on the path of every future feature.
"""

MEMORY_CATEGORY = postgresql.ENUM(
    "preference", "profile_fact", "safety_sensitive", name="memory_category", create_type=False
)
MEMORY_STATUS = postgresql.ENUM("active", "superseded", name="memory_status", create_type=False)

_TYPES = (
    MESSAGE_ROLE,
    GENERATION_STATUS,
    MODEL_PURPOSE,
    MEMORY_CATEGORY,
    MEMORY_STATUS,
)


def upgrade() -> None:
    bind = op.get_bind()
    for enum_type in _TYPES:
        enum_type.create(bind, checkfirst=False)

    op.create_table(
        "threads",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("title_generated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_threads_user_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_threads"),
    )
    op.create_index(op.f("ix_threads_user_id"), "threads", ["user_id"])
    op.create_index("ix_threads_user_id_created_at", "threads", ["user_id", "created_at"])

    op.create_table(
        "messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("parent_message_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("role", MESSAGE_ROLE, nullable=False),
        # §9.3, at the schema level: a `null` here bricks every later turn of the thread.
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("reasoning_content", sa.Text(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("branch_root_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("memory_extracted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_messages_thread_id_threads"
        ),
        sa.ForeignKeyConstraint(
            ["parent_message_id"], ["messages.id"], name="fk_messages_parent_message_id_messages"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_messages"),
    )
    op.create_index("ix_messages_thread_id_sequence", "messages", ["thread_id", "sequence"])
    op.create_index("ix_messages_parent_message_id", "messages", ["parent_message_id"])

    op.create_table(
        "generations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", GENERATION_STATUS, nullable=False),
        sa.Column("purpose", MODEL_PURPOSE, nullable=False),
        sa.Column("reasoning_effort", sa.Text(), nullable=False),
        sa.Column("usage_input_tokens", sa.Integer(), nullable=True),
        sa.Column("usage_cached_input_tokens", sa.Integer(), nullable=True),
        sa.Column("usage_output_tokens", sa.Integer(), nullable=True),
        sa.Column("estimated_input_tokens", sa.Integer(), nullable=True),
        sa.Column("context_hash", sa.Text(), nullable=True),
        sa.Column(
            "dropped_history_messages", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("dropped_memories", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("provider_request_id", sa.Text(), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_generations_user_id_users"),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_generations_message_id_messages"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_generations"),
        # §26.3's idempotency, scoped by user because the key is a client's own string.
        sa.UniqueConstraint(
            "user_id", "idempotency_key", name="uq_generations_user_id_idempotency"
        ),
    )
    op.create_index(op.f("ix_generations_user_id"), "generations", ["user_id"])
    op.create_index("ix_generations_message_id", "generations", ["message_id"])

    op.create_table(
        "user_memories",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("category", MEMORY_CATEGORY, nullable=False),
        sa.Column("source_turn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", MEMORY_STATUS, nullable=False),
        sa.Column("embedding", Vector(EMBEDDING_DIMENSIONS), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_memories_user_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_user_memories"),
    )
    op.create_index(op.f("ix_user_memories_user_id"), "user_memories", ["user_id"])
    op.create_index("ix_user_memories_user_id_status", "user_memories", ["user_id", "status"])
    op.create_index("ix_user_memories_source_turn_id", "user_memories", ["source_turn_id"])


def downgrade() -> None:
    op.drop_index("ix_user_memories_source_turn_id", table_name="user_memories")
    op.drop_index("ix_user_memories_user_id_status", table_name="user_memories")
    op.drop_index(op.f("ix_user_memories_user_id"), table_name="user_memories")
    op.drop_table("user_memories")

    op.drop_index("ix_generations_message_id", table_name="generations")
    op.drop_index(op.f("ix_generations_user_id"), table_name="generations")
    op.drop_table("generations")

    op.drop_index("ix_messages_parent_message_id", table_name="messages")
    op.drop_index("ix_messages_thread_id_sequence", table_name="messages")
    op.drop_table("messages")

    op.drop_index("ix_threads_user_id_created_at", table_name="threads")
    op.drop_index(op.f("ix_threads_user_id"), table_name="threads")
    op.drop_table("threads")

    # The enum types outlive the tables whose columns used them, so a downgrade that left
    # them behind would succeed here and break the next upgrade. Reversed, so a type is
    # dropped after every table that referenced it.
    bind = op.get_bind()
    for enum_type in reversed(_TYPES):
        enum_type.drop(bind, checkfirst=False)
