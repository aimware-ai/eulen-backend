"""A `not_checked` reason for a rung Eulen paced itself out of

Revision ID: 0012
Revises: 0011
Created: 2026-09-17

**One enum member, and it exists because §10.11 keeps four truths apart that a rate ceiling
would otherwise collapse into one.** §32.11 gained a production ceiling on discovery calls to
the configured search vendor (`web_search_requests_per_second`), and a call it refuses is
none of the states that already exist: it is not `error` — no provider was asked, so blaming
one would be a lie about a vendor — and it is not `empty` — Eulen never looked, so claiming
the web had nothing is a false statement about the student's subject. It is
`not_checked`/`rate_limited`: Eulen declined to ask, and expects to clear within seconds.

The value is added to `not_checked_reason`, the same type migration 0007 extended for
`quota_exhausted` and 0009 extended for its own case. It is deliberately **not used anywhere
in this migration** — Postgres refuses a newly added enum value inside the transaction that
added it — and `ADD VALUE` is expand-only and needs no backfill, so this is
backward-compatible with the application version that precedes it (§30.4): an older process
simply never writes the new member.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE not_checked_reason ADD VALUE IF NOT EXISTS 'rate_limited'")


def downgrade() -> None:
    # Left in place, for the reason migration 0007 records for `quota_exhausted`: Postgres
    # has no `ALTER TYPE ... DROP VALUE`, and removing it would mean recreating the type and
    # rewriting every column that uses it — against live data, in a rollback, which is the
    # one moment §30.4 exists to keep safe. An unused enum member costs nothing.
    pass
