"""Expand: answer feedback, follow-up questions, and their purpose

Revision ID: 0086
Revises: 0085
Created: 2026-12-14

Founder decisions, 2026-12-14 (`EULEN_BACKEND_ARCHITECTURE.md` §7.10, §7.11, §32.124): a student
may mark an answer helpful or not, with optional reasons and a note, kept per answer and per
account and read only internally; and a finished answer carries up to three short questions the
student might ask next, written by Eulen at its own cost.

- **`answer_feedback`**: one row per `(message_id, user_id)` — the primary key, so a second
  rating by the same reader replaces the first (`chat.feedback.record`). `rating` is the new
  native enum `answer_rating` (`helpful`, `not_helpful`); `reasons` a text array, empty by
  default, held to `not_helpful` by a check; `note` nullable text of at most 1,000 characters,
  also checked; `updated_at` beside §4.2's `created_at`. Both foreign keys cascade on delete: a
  rating is about one answer by one account and means nothing without either. Neither row is
  ever hard-deleted today (§4.6, §7.4), so the cascade only states what an operator's erasure
  would have to do.
- **`messages.follow_ups`** (jsonb, not null, default `'[]'`): the questions written beneath an
  answer, in order. Every existing message reads as having none, which is the truth.
- **`model_purpose` gains `follow_ups`**: the call that writes them, admitted to §9.4's closed
  enum under its admission rule (§32.124). Not used in this migration: Postgres refuses a new
  enum value inside the transaction that added it.

**Expand-only** (§30.4). A new table and type, a column with a server default and an enum value:
the previous application version reads none of them and runs unchanged.

**Renderable offline.** DDL only; `alembic upgrade --sql` shows it.

**Rollback.** The downgrade drops the table, its type and the column. Every rating and every
stored follow-up is lost; answers read as they did before this revision. The enum value is left
in place: Postgres cannot drop one, and recreating the type would rewrite every generation row
(0038's reasoning); the previous release never writes it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0086"
down_revision: str | None = "0085"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ANSWER_RATING = postgresql.ENUM("helpful", "not_helpful", name="answer_rating", create_type=False)


def upgrade() -> None:
    op.execute("ALTER TYPE model_purpose ADD VALUE IF NOT EXISTS 'follow_ups'")
    ANSWER_RATING.create(op.get_bind(), checkfirst=False)
    op.create_table(
        "answer_feedback",
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rating", ANSWER_RATING, nullable=False),
        sa.Column(
            "reasons",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("message_id", "user_id", name="pk_answer_feedback"),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["messages.id"],
            name="fk_answer_feedback_message_id_messages",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_answer_feedback_user_id_users",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "rating = 'not_helpful' OR cardinality(reasons) = 0",
            name="reasons_only_when_not_helpful",
        ),
        sa.CheckConstraint(
            "note IS NULL OR char_length(note) <= 1000",
            name="note_is_bounded",
        ),
    )
    op.create_index("ix_answer_feedback_user_id", "answer_feedback", ["user_id"])
    op.add_column(
        "messages",
        sa.Column(
            "follow_ups",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("messages", "follow_ups")
    op.drop_index("ix_answer_feedback_user_id", table_name="answer_feedback")
    op.drop_table("answer_feedback")
    ANSWER_RATING.drop(op.get_bind(), checkfirst=False)
