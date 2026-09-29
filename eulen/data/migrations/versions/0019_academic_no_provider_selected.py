"""A `not_checked` reason for an academic rung whose plan selected no provider

Revision ID: 0019
Revises: 0018
Created: 2026-09-29

**One enum member, for the same reason 0012 added `rate_limited`.** The academic rung fans out
to a per-language plan (`eulen/knowledge/external/plans.py`), and when that plan selects no
provider — none is applicable to the turn's language and none was reachable through translation
— the rung used to report `empty`. That is a false statement about a student's coursework: no
provider was queried, so "the literature had nothing on this" was never learned. It is
`not_checked`/`no_provider_selected`: nothing was asked of anybody.

It is deliberately distinct from `router_did_not_select`, which is §10.2's *source-level*
classifier declining to name the rung at all. Here the rung was named and consulted; its own
provider plan then came up empty. §25.3's capability-state distribution groups by this column,
so collapsing the two would erase the difference between "the router is skipping academic" and
"the deployment has no academic provider for this language".

The value is added to `not_checked_reason`, the same type 0007, 0012 and 0016 extended. It is
deliberately **not used anywhere in this migration** — Postgres refuses a newly added enum value
inside the transaction that added it — and `ADD VALUE` is expand-only and needs no backfill, so
this is backward-compatible with the application version that precedes it (§30.4): an older
process simply never writes the new member.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE not_checked_reason ADD VALUE IF NOT EXISTS 'no_provider_selected'")


def downgrade() -> None:
    # Left in place, for the reason migration 0007 records for `quota_exhausted`: Postgres
    # has no `ALTER TYPE ... DROP VALUE`, and removing it would mean recreating the type and
    # rewriting every column that uses it — against live data, in a rollback, which is the
    # one moment §30.4 exists to keep safe. An unused enum member costs nothing.
    pass
