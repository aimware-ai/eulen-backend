"""Contract: drop `council_takes.generation_id`

Revision ID: 0039
Revises: 0038
Created: 2026-10-17

**The contract step 0026 deferred** (§30.4's expand, migrate, contract). Migration 0026 added
`provider_request_id` and stopped writing `generation_id`, leaving the column mapped and in
place for a rolling deploy. This release unmaps it (`agent.models.CouncilTake`) and drops it.

**Why one release rather than two.** §30.4 separates a destructive drop from the code change
that stopped using the column by one release, so a running previous version never selects a
column that is gone. No release of this application has been deployed (founder, 2026-10-17), so
no running version maps the column and the separation protects nothing.

**No meaningful data is discarded, and that was checked rather than assumed.** Every value the
column ever held was a `uuid.uuid4()` minted inside `eulen/agent/council.py` for that row alone
(`_take`, `_review` and `_synthesise` before commit `bfcc3c3`). It was never sent to the provider,
logged, returned by an API, or referenced by any other row; the one place it appeared outside its
row is §25.4's account archive, which copies every mapped column, and there it is the same random
id. A random identifier that nothing else names carries no information. What it was meant to
provide, tracing a take to its call, is `provider_request_id`, the same identifier the ledger's
cost row carries (§13.2, §25.2).

**Renderable offline.** One `ALTER TABLE`; `alembic upgrade --sql` shows it as it runs.

**Rollback.** The downgrade restores the nullable column, empty, which is the shape the previous
release maps and never writes. The dropped values are not restored because they named nothing.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("council_takes", "generation_id")


def downgrade() -> None:
    op.add_column(
        "council_takes",
        sa.Column("generation_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
