"""What a reasoning setting actually cost, beside what it asked for

Revision ID: 0014
Revises: 0013
Created: 2026-09-19

**One nullable column, expand-only** (§30.4). `generations.reasoning_effort` has recorded
what Eulen *asked* the model to spend since migration 0001, and nothing has ever recorded
what that request actually consumed. The route reports the split — reasoning tokens inside
`completion_tokens` — and this backend was discarding it (`eulen/inference/client.py`'s
`usage_from` read only the cached-input detail).

That gap is why the reasoning-effort experiment in `eval/thinking/` had to measure out of
band: §25.3 watches the cached-versus-uncached ratio for prefix-cache regressions and had
no equivalent handle on the reasoning dial at all, so a change in what a level costs — the
provider's, or a future change to `LADDER` — would have been invisible in production.

**It is a breakdown of `usage_output_tokens`, not a fourth quantity.** Reasoning is billed
at the output rate and is already inside the output count, so nothing about §18.6's
settlement, §25.2's ledger or the Tinybird cost stream changes, and none of them reads this
column. A migration that altered any of those would be repricing history; this one does not.

**Null rather than zero by default, and no backfill.** Null means the route did not report
the breakdown, which is a real and observed state — the same endpoint omits
`completion_tokens_details` on some responses (`eval/thinking/route_contract.json`). Rows
written before this column existed are genuinely unknown, and writing zeros into them would
manufacture a measurement that was never taken. The previous application version runs
unchanged against this schema, and the rollback drops a column nothing reads.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "generations",
        sa.Column("usage_reasoning_tokens", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("generations", "usage_reasoning_tokens")
