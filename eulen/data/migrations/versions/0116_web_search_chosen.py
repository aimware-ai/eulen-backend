"""Expand: `users.web_search_chosen`, whether the web-search switch is the person's own

Revision ID: 0116
Revises: 0115
Created: 2026-12-31

**`web_search_enabled` does not say who set it.** It defaults to `false`, so a person who turned
web search off and one who never touched it hold the same row. Web search is to be on by default
from the Terms of 2027-02-08 (founder, 2026-12-31, §32.160), and that default must never override a
person's own choice, so the choice has to be told from the default first.

**A second column, and the first one unchanged.** Making `web_search_enabled` nullable would say
the same in one column, but the version running while this migration runs returns it as a boolean
that cannot be null, so `GET /v1/me` would fail for every account made null.

**What the existing rows become.** A stored `true` was always chosen, because nothing but the person
writes it, and is marked so. A stored `false` cannot be told from the default: the row has no
time of change, and no other table or event records a change of preference. It reads as not chosen.

**A release ahead of the code that needs it**, for the reason 0113 gives. Only `api` runs
migrations, the scheduler and the workers start on their own, and every one of them reads `users`:
code that maps the column, shipped beside this migration, could start before it had run and fail on
every account. So this release changes no code.

**Expand-only (§30.4).** The previous version neither reads nor writes the column, and a row it
inserts takes the default. What it writes to `web_search_enabled` meanwhile stays true to the
person: a `true` is a choice whether or not it is marked, and turning off a switch marked here
leaves it marked.

**It does not wait long for the table.** Adding a column needs `users` to itself for an instant,
and every request reads `users`. Rather than queue them behind itself, the migration gives up after
`LOCK_TIMEOUT` and fails the deploy, changing nothing. The deploy is run again.

**Renderable offline.** One `ADD COLUMN` with a constant default, which rewrites no row, and one
`UPDATE` of the accounts with web search on.

**Rollback.** A deploy of the previous image needs no downgrade. The downgrade drops the column,
and with it which people turned web search off themselves (`OPERATIONS.md` §8).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0116"
down_revision: str | None = "0115"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"
"""How long the migration waits for the table before it fails the deploy instead of queueing
requests behind itself."""


def upgrade() -> None:
    op.execute(f"SELECT set_config('lock_timeout', '{LOCK_TIMEOUT}', true)")
    op.add_column(
        "users",
        sa.Column(
            "web_search_chosen", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.execute("UPDATE users SET web_search_chosen = true WHERE web_search_enabled")


def downgrade() -> None:
    op.drop_column("users", "web_search_chosen")
