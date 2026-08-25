"""The per-user reasoning-temperature default

Revision ID: 0004
Revises: 0003
Created: 2026-08-24

§9.5's dial, persisted on `users` as §4.2's `reasoning_default` column.

**One column and one type, which is the whole of Phase 5's schema.** The inference layer
persists nothing else: a model call's tokens already reach `credit_ledger` (migration
0003) and its transcript belongs to `generations`, which arrives with the conversation
system in Phase 6. Admission control holds its semaphore and its queue in Redis (§4.4),
where they are ephemeral by design — a queue position that survived a restart would be a
position for a request nobody is waiting on.

**The column is `not null` with a server default**, so it is backward-compatible with the
application version that precedes it (§30.4): rows written by that version get `medium`
from the default, and code that has never heard of the column is unaffected by it.
Expand-migrate-contract means exactly this — no rewrite, no window in which a row is
invalid, and nothing a rollback would have to undo against live data.

**`medium` is a founder decision, not a schema convenience** (2026-08-24). It decides what
a student's first turn feels like and, at §18.3's weights, what a tier's window buys. The
reasoning is recorded on `DEFAULT_REASONING_TEMPERATURE` in `eulen/accounts/models.py`
rather than here, so the value and its justification cannot drift apart.

**The tier gate is deliberately not a constraint.** Idle may not select `high` (§9.5), and
that is enforced in the entitlement layer where it can produce a typed, honest refusal
(§26.3). A `CHECK` here would instead make it a database error — and would leave a paused
Mach subscriber's stored `high` unreadable, which is the opposite of §32.58's rule that
dormancy is computed rather than materialised.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

REASONING_TEMPERATURE = postgresql.ENUM(
    "low", "medium", "high", name="reasoning_temperature", create_type=False
)
"""§9.5's three dial positions.

Created explicitly below rather than inline in `add_column`, following migrations 0002
and 0003: an inline `sa.Enum(...)` emits `CREATE TYPE` on every use, which is invisible
until the second use fails.

The **wire** vocabulary is not stored anywhere — it is derived per request from this value
and the call's `purpose` through §9.5's ladder. A column carrying it would have to hold the
internal rung, which is not a position a student can select and therefore not a
preference.
"""


def upgrade() -> None:
    bind = op.get_bind()
    REASONING_TEMPERATURE.create(bind, checkfirst=False)
    op.add_column(
        "users",
        sa.Column(
            "reasoning_default",
            REASONING_TEMPERATURE,
            nullable=False,
            server_default="medium",
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "reasoning_default")
    # The type outlives the column that used it, exactly as migration 0003 records: a
    # downgrade that leaves it behind succeeds quietly, and the *next* upgrade fails with
    # `type "reasoning_temperature" already exists` — on the run an operator does under
    # pressure, after rolling something back.
    REASONING_TEMPERATURE.drop(op.get_bind(), checkfirst=False)
