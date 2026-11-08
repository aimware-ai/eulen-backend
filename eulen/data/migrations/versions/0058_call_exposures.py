"""The 31-day cost ceiling is enforced per provider call

Revision ID: 0058
Revises: 0057
Created: 2026-11-08

**Why** (`EULEN_BACKEND_ARCHITECTURE.md` §32.108). The ceiling used to be checked per action
against a generic worst case, because an action's real prompts did not exist yet. It is now
checked as each call leaves, against that call's own bound, which needs a durable record of
what is in flight: `call_exposures`. A row lives for the length of one call.

`failure_cause` gains `cost_ceiling`, the outcome of a call that was not made because its worst
case did not fit.

The rollback drops the table and rebuilds the type without the new label, clearing it from any
row that carries it first: Postgres has no `DROP VALUE`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0058"
down_revision: str | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LABELS_BEFORE = (
    "timeout",
    "busy",
    "rejected",
    "server",
    "connection",
    "wire_contract",
    "empty_response",
    "credential",
    "not_configured",
    "unknown",
)


def upgrade() -> None:
    op.execute("ALTER TYPE failure_cause ADD VALUE IF NOT EXISTS 'cost_ceiling'")
    op.create_table(
        "call_exposures",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("reservation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("credits", sa.Numeric(18, 6), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_call_exposures_user_id_users"),
    )
    op.create_index("ix_call_exposures_user_id", "call_exposures", ["user_id"])
    op.create_index("ix_call_exposures_reservation_id", "call_exposures", ["reservation_id"])


def downgrade() -> None:
    op.drop_index("ix_call_exposures_reservation_id", table_name="call_exposures")
    op.drop_index("ix_call_exposures_user_id", table_name="call_exposures")
    op.drop_table("call_exposures")
    op.execute("UPDATE generations SET failure_cause = NULL WHERE failure_cause = 'cost_ceiling'")
    op.execute("ALTER TYPE failure_cause RENAME TO failure_cause_with_ceiling")
    labels = ", ".join(f"'{label}'" for label in _LABELS_BEFORE)
    op.execute(f"CREATE TYPE failure_cause AS ENUM ({labels})")
    op.execute(
        "ALTER TABLE generations ALTER COLUMN failure_cause TYPE failure_cause "
        "USING failure_cause::text::failure_cause"
    )
    op.execute("DROP TYPE failure_cause_with_ceiling")
