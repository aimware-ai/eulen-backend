"""Give a generation a shape that says how it ended, why it failed, and where its time went

Revision ID: 0038
Revises: 0037
Created: 2026-10-16

**Expand-only** (§30.4). One new enum type, one new value on an existing one, and ten
nullable columns on `generations`. Nothing is rewritten or backfilled, and the previous
application version runs unchanged against this schema: it reads none of these columns and
every insert it makes leaves them null.

**Four facts this table could not hold, each of which an investigation needed.**

1. **`finish_reason`** — discarded by `chat/turn.py`'s `translate`, so a turn cut off at the
   output bound and a turn the model chose to end were the same row. A `low`-arm turn in
   `eval/thinking/runs/primary.jsonl` reported 17,007 output tokens against a
   `config/base.py` bound of 16,000, and nothing anywhere recorded whether the stream had
   stopped because it had run out of room. It is text rather than an enum, for
   `reasoning_effort`'s reason: it records what the route said on the day it said it.
2. **`failure_cause`** — a closed Eulen-owned vocabulary (`eulen.accounts.metering`), never
   the provider's own text (§21.1, §4.6). Every failed generation recorded
   `provider_unavailable` and nothing else, so the 109 failed turns in
   `eval/thinking/runs/*.jsonl` — a `402` spend limit and a lost Redis connection, two
   causes with two different remedies — were one value, and telling them apart meant reading
   a prose report instead of the rows that recorded the failures.
3. **The eight phase instants** — `queued_at` through `finished_at`. §25.3 gates quality on
   "queue depth and wait time by priority class", and the only latency this product recorded
   per turn was the rung-level `retrieval_events.latency_ms`; a turn's own phases existed
   only in a log line with no duration in it. Measured from the committed runs, p50 time to
   the first answer delta was 93.2 s and p95 386.9 s.
4. Nothing else. The columns that were already here — `error_code`, the `dropped_*` trio,
   `usage_*` — are unchanged.

**Why no backfill, and why that is the honest choice.** A released generation cannot be
classified after the fact: its `finish_reason` was discarded before it was written, and its
phases were never marked, so any value filled in here would be invented. Leaving them null
says only that the fact was not recorded, which is what was true — the same judgement
`0037` records for `unaccounted_credits`.

**`truncated` is added to `generation_status` and never removed.** Postgres has no
`ALTER TYPE ... DROP VALUE`, so `downgrade` leaves the member on the type; an unused member
costs nothing, which is the same note migrations `0012` and `0018` carry. The statement is
last in `upgrade` so that nothing after it could use a value the transaction has not yet
committed.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FAILURE_CAUSE = postgresql.ENUM(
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
    name="failure_cause",
    create_type=False,
)

PHASES: tuple[str, ...] = (
    "queued_at",
    "classified_at",
    "retrieved_at",
    "generation_started_at",
    "admitted_at",
    "first_reasoning_at",
    "first_content_at",
    "finished_at",
)


def upgrade() -> None:
    bind = op.get_bind()
    FAILURE_CAUSE.create(bind, checkfirst=False)

    op.add_column("generations", sa.Column("finish_reason", sa.Text(), nullable=True))
    op.add_column("generations", sa.Column("failure_cause", FAILURE_CAUSE, nullable=True))
    for phase in PHASES:
        # `datetime` maps to `timestamptz` through `eulen.data.base`'s annotation map, and
        # spelled out here so the migration does not depend on that map to be correct.
        op.add_column(
            "generations",
            sa.Column(phase, sa.DateTime(timezone=True), nullable=True),
        )

    op.execute("ALTER TYPE generation_status ADD VALUE IF NOT EXISTS 'truncated'")


def downgrade() -> None:
    for phase in reversed(PHASES):
        op.drop_column("generations", phase)
    op.drop_column("generations", "failure_cause")
    op.drop_column("generations", "finish_reason")
    # `truncated` is left on `generation_status`: see this migration's docstring.
    FAILURE_CAUSE.drop(op.get_bind(), checkfirst=False)
