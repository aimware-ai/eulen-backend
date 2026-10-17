"""`model_purpose` gains `deep_research_round`

Revision ID: 0038
Revises: 0037
Created: 2026-10-17

**Expand-only** (§30.4). `ADD VALUE` adds an enum member and backfills nothing — no existing row
can hold it, and an older application version never writes it — so the previous version runs
unchanged against this schema. Not used in this migration: Postgres refuses a new enum value
inside the transaction that added it.

**Why the value is needed at all.** A Deep Research run's research batches — the tool-calling
rounds of §12.3 — were recorded under `deep_research_plan`, so §25.2's ledger could not tell
what a run *planned* from what it *researched*, and the batches make most of a run's model
calls. `Purpose.DEEP_RESEARCH_ROUND` is admitted to §9.4's closed enum under its
admission rule (§32.84), and `generations.purpose` is the column a recorded call carries.

**Rows written before this are left as they are.** A batch recorded before the value existed
carries `deep_research_plan`, and nothing in such a row tells a plan from a round reliably, so
reclassifying them would be a guess written over a fact. The boundary is this migration's date.

**No downgrade.** Postgres has no `ALTER TYPE ... DROP VALUE`, and recreating the type to remove
one would rewrite every generation row — the same reasoning 0007, 0009, 0012, 0018 and 0036
record. The value is left in place; the previous release never writes it.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE model_purpose ADD VALUE IF NOT EXISTS 'deep_research_round'")


def downgrade() -> None:
    """Nothing to undo: Postgres cannot drop an enum value, and recreating the type to remove
    one would rewrite every row that uses any of them."""
