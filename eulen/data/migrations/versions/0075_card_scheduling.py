"""Expand: schedule each card, record how a review was answered, and where a set came from

Revision ID: 0075
Revises: 0074
Created: 2026-12-09

**`card_schedules`** — one row per card a student has reviewed since scheduling began: its FSRS
state (`state`, `step`, `stability`, `difficulty`), when it is next due, when it was last
reviewed, and its review and lapse counts (§16.3, `eulen/workspace/card_scheduling.py`). Indexed
on `(user_id, due_at)`, which is the due queue's whole read. A card with no row is new; nothing
is backfilled, because the attempts recorded before this revision were never scheduled and
replaying them now would invent review times nobody chose.

**`card_set_attempts.scope`** (`set`, `retake`, `cards`), with the retakes already stored
backfilled as `retake` from `retake_of_attempt_id`, and **`card_set_attempts.idempotency_key`**,
unique per student, key and set, so a retried review is the attempt the first request stored.

**`card_attempts.confident`** (a right answer marked as a guess) and **`card_attempts.self_graded`**
(a short-answer verdict that is the student's own), defaulting to null and `false`.

**`card_sets.source_kind`, `source_id`, `source_thread_id`** — what a generated set was made
from, checked to name a kind and an id together and a thread only for an answer.

**Expand-migrate-contract (§30.4).** Every new column is nullable or carries a constant default,
so Postgres rewrites no row, and the application version before this one neither reads nor
writes any of them. The one `UPDATE` touches only retakes.

**Renderable offline.** Types, a table, columns, an index, constraints and one `UPDATE`;
`alembic upgrade --sql` shows each.

**Rollback.** The downgrade drops the table, the columns and their types. What it discards is
every card's schedule (each card is new again), which attempts were guesses or self-graded,
each attempt's scope and key, and each set's source; the attempts and their verdicts stay.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0075"
down_revision: str | None = "0074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEDULE_STATE = postgresql.ENUM(
    "learning", "review", "relearning", name="card_schedule_state", create_type=False
)
ATTEMPT_SCOPE = postgresql.ENUM(
    "set", "retake", "cards", name="card_attempt_scope", create_type=False
)
SOURCE_KIND = postgresql.ENUM(
    "document", "library_item", "message", name="card_set_source_kind", create_type=False
)


def upgrade() -> None:
    bind = op.get_bind()
    SCHEDULE_STATE.create(bind, checkfirst=False)
    ATTEMPT_SCOPE.create(bind, checkfirst=False)
    SOURCE_KIND.create(bind, checkfirst=False)

    op.create_table(
        "card_schedules",
        sa.Column("card_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("state", SCHEDULE_STATE, nullable=False),
        sa.Column("step", sa.Integer(), nullable=True),
        sa.Column("stability", sa.Float(), nullable=True),
        sa.Column("difficulty", sa.Float(), nullable=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reps", sa.Integer(), nullable=False),
        sa.Column("lapses", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["card_id"], ["cards.id"], name="fk_card_schedules_card_id_cards"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_card_schedules_user_id_users"),
    )
    op.create_index("ix_card_schedules_user_id", "card_schedules", ["user_id"])
    op.create_index("ix_card_schedules_user_id_due_at", "card_schedules", ["user_id", "due_at"])

    op.add_column(
        "card_set_attempts",
        sa.Column("scope", ATTEMPT_SCOPE, server_default="set", nullable=False),
    )
    op.execute(
        "UPDATE card_set_attempts SET scope = 'retake' WHERE retake_of_attempt_id IS NOT NULL"
    )
    op.add_column("card_set_attempts", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.create_unique_constraint(
        "uq_card_set_attempts_user_id_idempotency_key_card_set_id",
        "card_set_attempts",
        ["user_id", "idempotency_key", "card_set_id"],
    )

    op.add_column("card_attempts", sa.Column("confident", sa.Boolean(), nullable=True))
    op.add_column(
        "card_attempts",
        sa.Column("self_graded", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )

    op.add_column("card_sets", sa.Column("source_kind", SOURCE_KIND, nullable=True))
    op.add_column("card_sets", sa.Column("source_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column(
        "card_sets", sa.Column("source_thread_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_check_constraint(
        "source_reference",
        "card_sets",
        "(source_kind IS NULL) = (source_id IS NULL)"
        " AND (source_thread_id IS NULL OR source_kind = 'message')",
    )


def downgrade() -> None:
    op.drop_constraint("source_reference", "card_sets", type_="check")
    op.drop_column("card_sets", "source_thread_id")
    op.drop_column("card_sets", "source_id")
    op.drop_column("card_sets", "source_kind")

    op.drop_column("card_attempts", "self_graded")
    op.drop_column("card_attempts", "confident")

    op.drop_constraint(
        "uq_card_set_attempts_user_id_idempotency_key_card_set_id",
        "card_set_attempts",
        type_="unique",
    )
    op.drop_column("card_set_attempts", "idempotency_key")
    op.drop_column("card_set_attempts", "scope")

    op.drop_index("ix_card_schedules_user_id_due_at", table_name="card_schedules")
    op.drop_index("ix_card_schedules_user_id", table_name="card_schedules")
    op.drop_table("card_schedules")

    bind = op.get_bind()
    SOURCE_KIND.drop(bind, checkfirst=False)
    ATTEMPT_SCOPE.drop(bind, checkfirst=False)
    SCHEDULE_STATE.drop(bind, checkfirst=False)
