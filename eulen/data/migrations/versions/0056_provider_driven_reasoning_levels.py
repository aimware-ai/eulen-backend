"""Reasoning levels become the served model's, and one metered action covers them all

Revision ID: 0056
Revises: 0055
Created: 2026-11-07

**Why** (founder decision, 2026-11-07). The levels a student chooses from are now exactly the
levels the served model accepts, declared in configuration (`config.base.inference_reasoning_
levels`) rather than fixed in an Eulen ladder (`eulen/accounts/reasoning.py`). A schema that
named one model's levels would make every model change a migration, so this removes the two
places it did:

**1. `users.reasoning_default` and `users.council_reasoning_default` become nullable text.**
Null means "the configured default", which is also what a stored level the served model no
longer accepts reads as (`ReasoningLevels.resolve`). Every stored value is reset to null — the
founder's decision for the change of ladder, and there was no production data to keep — and
the `reasoning_temperature` type, which only these two columns used, is dropped.

**2. `credit_action` is recreated with one message action.** `low_`, `medium_` and
`high_reasoning_message` become `reasoning_message`, and the level a turn was sent at is
recorded where a model call is: **`ledger_lines.reasoning_level`**, a new nullable text column
(null for a call sent without a level — an embedding, a rerank, a transcription — and for every
vendor line). The type is recreated rather than extended, because Postgres cannot drop an enum
value and a type carrying three members nothing may write is a schema that says something
false; any row holding one of them is mapped onto `reasoning_message`. `document_export`, which
migration 0018 added and nothing has ever written (0036 records it as unused), is not carried
into the new type for the same reason.

**Not expand-only, deliberately.** §30.4's expand-migrate-contract rule exists to keep live data
readable by the previous release; Eulen has not launched and holds no production rows (founder,
2026-11-07), so this contracts in one step rather than leaving the old shape behind.

**Locks.** Rewriting `credit_ledger.action` and `users`' two columns takes `ACCESS EXCLUSIVE` on
both tables until commit. The rollback restores 0055's shape: the two columns as
`reasoning_temperature` set to its old default `medium` (no stored level survives the round
trip, because the new levels are not the old ones), and `credit_action` with its old members, every
`reasoning_message` row mapped onto `medium_reasoning_message` — the level it was sent at is not
an action in that shape, and `ledger_lines.reasoning_level` is dropped.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0056"
down_revision: str | None = "0055"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CREDIT_ACTION_AFTER = postgresql.ENUM(
    "reasoning_message",
    "council_deliberation",
    "attachment_processing",
    "deep_research",
    "web_search_call",
    "agent_task",
    "library_indexing",
    "memory_embedding",
    "writer_draft",
    name="credit_action",
    create_type=False,
)
"""`credit_action` after this migration: `metering.Action`'s values, in declaration order."""

_CREDIT_ACTION_BEFORE = postgresql.ENUM(
    "low_reasoning_message",
    "medium_reasoning_message",
    "high_reasoning_message",
    "council_deliberation",
    "attachment_processing",
    "deep_research",
    "web_search_call",
    "agent_task",
    "library_indexing",
    "memory_embedding",
    "document_export",
    "writer_draft",
    name="credit_action",
    create_type=False,
)
"""`credit_action` as 0055 left it: 0003's members and every value 0009, 0018 and 0036 added."""

_REASONING_TEMPERATURE = postgresql.ENUM(
    "low", "medium", "high", name="reasoning_temperature", create_type=False
)
"""The type 0004 created and this migration drops; recreated only by the downgrade."""

_TO_ONE_ACTION = (
    "ALTER TABLE credit_ledger ALTER COLUMN action TYPE credit_action USING ("
    "CASE WHEN action::text IN "
    "('low_reasoning_message', 'medium_reasoning_message', 'high_reasoning_message') "
    "THEN 'reasoning_message' ELSE action::text END)::credit_action"
)
"""Every per-dial row becomes the one message action; every other row keeps its value."""

_TO_PER_DIAL_ACTIONS = (
    "ALTER TABLE credit_ledger ALTER COLUMN action TYPE credit_action USING ("
    "CASE WHEN action::text = 'reasoning_message' THEN 'medium_reasoning_message' "
    "ELSE action::text END)::credit_action"
)
"""The rollback's mapping: the level a turn ran at is not an action in 0055's shape."""


def _recreate_credit_action(replacement: postgresql.ENUM, rewrite: str) -> None:
    """Replace `credit_action` with `replacement`, rewriting `credit_ledger.action` by
    `rewrite` — a fixed statement, never one assembled from values."""
    bind = op.get_bind()
    op.execute("ALTER TYPE credit_action RENAME TO credit_action_retired")
    replacement.create(bind, checkfirst=False)
    op.execute(rewrite)
    op.execute("DROP TYPE credit_action_retired")


def upgrade() -> None:
    for column in ("reasoning_default", "council_reasoning_default"):
        # Default and NOT NULL go first: the type change writes NULL into every row, which a
        # NOT NULL column refuses wherever a user row exists.
        op.alter_column("users", column, server_default=None, nullable=True)
        op.alter_column("users", column, type_=sa.Text(), postgresql_using="NULL::text")
    _REASONING_TEMPERATURE.drop(op.get_bind(), checkfirst=False)

    _recreate_credit_action(_CREDIT_ACTION_AFTER, _TO_ONE_ACTION)

    op.add_column("ledger_lines", sa.Column("reasoning_level", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("ledger_lines", "reasoning_level")

    _recreate_credit_action(_CREDIT_ACTION_BEFORE, _TO_PER_DIAL_ACTIONS)

    _REASONING_TEMPERATURE.create(op.get_bind(), checkfirst=False)
    for column in ("reasoning_default", "council_reasoning_default"):
        op.alter_column(
            "users",
            column,
            type_=_REASONING_TEMPERATURE,
            nullable=True,
            postgresql_using="'medium'::reasoning_temperature",
        )
        op.alter_column("users", column, server_default=sa.text("'medium'"), nullable=False)
