"""Expand: the work record, its purpose, and auto-resume

Revision ID: 0083
Revises: 0082
Created: 2026-12-13

Founder decisions, 2026-12-13 (`EULEN_BACKEND_ARCHITECTURE.md` §8.6.1, §7.9, §32.123): long work
in a conversation keeps an authoritative record of its objective, requirements, stages, decisions
and what was set aside, carried into every turn and every agentic surface started from the
thread; and work the usage window could not hold may wait and continue by itself, a setting the
student controls.

- **`work_records`**: one row per version of a thread's record, covering the thread through one
  message (`chat.models.WorkRecordRow`). Unique on `(thread_id, through_message_id)`, which is the
  maintenance job's claim (§24.3); indexed by `(thread_id, through_sequence)` for a turn's read.
- **`model_purpose` gains `work_record`**: the evaluator call that keeps a record, admitted to
  §9.4's closed enum under its admission rule (§32.123). Not used in this migration: Postgres
  refuses a new enum value inside the transaction that added it.
- **`users.auto_resume`** (boolean, not null, default true): the founder chose on by default.
- **`turn_requests.resume_at`** (timestamptz, nullable): when a submission the window could not
  hold may start. Null on every existing row, which is the truth: none is waiting for a window.

**Expand-only** (§30.4). A new table, a nullable column, a column with a server default and an
enum value: the previous application version reads none of them and runs unchanged.

**Renderable offline.** DDL only; `alembic upgrade --sql` shows it.

**Rollback.** The downgrade drops the table and both columns. Every record version is lost and
each thread's next refresh starts its record again from the messages in its window; a waiting
submission loses its `resume_at` and is started, or refused for its window, on the next sweep, as
before this revision. The enum value is left in place: Postgres cannot drop one, and recreating
the type would rewrite every generation row (0038's reasoning); the previous release never writes
it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0083"
down_revision: str | None = "0082"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE model_purpose ADD VALUE IF NOT EXISTS 'work_record'")
    op.create_table(
        "work_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("through_message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("through_sequence", sa.Integer(), nullable=False),
        sa.Column("record", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_work_records"),
        sa.ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_work_records_thread_id_threads"
        ),
        sa.ForeignKeyConstraint(
            ["through_message_id"],
            ["messages.id"],
            name="fk_work_records_through_message_id_messages",
        ),
        sa.UniqueConstraint(
            "thread_id",
            "through_message_id",
            name="uq_work_records_thread_id_through_message_id",
        ),
    )
    op.create_index(
        "ix_work_records_thread_id_through_sequence",
        "work_records",
        ["thread_id", "through_sequence"],
    )
    op.add_column(
        "users",
        sa.Column("auto_resume", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.add_column(
        "turn_requests", sa.Column("resume_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("turn_requests", "resume_at")
    op.drop_column("users", "auto_resume")
    op.drop_index("ix_work_records_thread_id_through_sequence", table_name="work_records")
    op.drop_table("work_records")
