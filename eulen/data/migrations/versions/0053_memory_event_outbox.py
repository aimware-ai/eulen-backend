"""The outbox in front of the memory event log

Revision ID: 0053
Revises: 0052
Created: 2026-10-22

**Expand-only** (§30.4): one new table, which the previous application version neither reads
nor writes — it streams memory events itself, as it always has.

- **`memory_event_outbox`** — one row per memory transition (§11.6) not yet appended to the
  Tinybird event log (`eulen/analytics/memory_outbox.py`). A memory write used to send its
  event over HTTP from inside its own transaction: under the student's account lock, and
  standing when the write rolled back. The row is now written beside the change and sent by a
  scheduled drain after it commits, retried with backoff, and deleted once delivered. It
  carries ids, the action, the category and the actor — never a fact's text (§4.6).
  It has no foreign key to `users`: the key's `FOR KEY SHARE` on the student's row deadlocks
  a panel edit against the judge holding `lock_account` (`FOR UPDATE` on that row), and a row
  of ids deleted once sent has nothing for a key to protect. Without the key it is not a
  user-scoped table, so the account it is about is `subject_user_id`, as on `account_exports`
  (founder decision 2026-10-22).

The rollback drops the table. Events still in it are lost to the analytics copy, which is
what an unsent event cost before this revision; `user_memories`, the live store, is untouched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0053"
down_revision: str | None = "0052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "memory_event_outbox",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("memory_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_memory_event_outbox"),
    )
    op.create_index(
        "ix_memory_event_outbox_subject_user_id", "memory_event_outbox", ["subject_user_id"]
    )
    # The drain's whole predicate: what has come due.
    op.create_index(
        "ix_memory_event_outbox_next_attempt_at", "memory_event_outbox", ["next_attempt_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_memory_event_outbox_next_attempt_at", table_name="memory_event_outbox")
    op.drop_index("ix_memory_event_outbox_subject_user_id", table_name="memory_event_outbox")
    op.drop_table("memory_event_outbox")
