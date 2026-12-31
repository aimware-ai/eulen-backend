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
writes it, and is marked so. A stored `false` was chosen by whoever has a `web_search_call` in
`credit_ledger`: a search is admitted there only after the switch was found on, so they turned it on
and later off. Any other `false` cannot be told from the default. The row has no time of change and
no event records one, so somebody who turned web search on and off again without a search being
admitted in between reads as never having chosen.

**A release ahead of the code that needs it**, for the reason 0113 gives. Only `api` runs
migrations, the scheduler and the workers start on their own, and every one of them reads `users`:
code that maps the column, shipped beside this migration, could start before it had run and fail on
every account. So this release changes no code.

**Expand-only (§30.4).** The previous version neither reads nor writes the column, and a row it
inserts takes the default. What it writes to `web_search_enabled` meanwhile stays true to the
person: a `true` is a choice whether or not it is marked, and turning off a switch marked here
leaves it marked.

**The ledger is read before `users` is locked.** `ADD COLUMN` takes `users` for itself until the
migration commits, and every request reads `users`. No index serves the ledger by action, so finding
who searched reads the whole table. That goes into a temporary table first, while requests carry on;
what then happens under the lock is the column and the marking. Somebody whose first search and
turning off both fall between that read and the lock is missed.

**It does not wait long for `users`.** Requests that arrive while it waits stand behind it. After
`LOCK_TIMEOUT` it gives up and fails the deploy, changing nothing, so they wait no longer than that
for it to begin. The deploy is run again.

**Renderable offline.** `ADD COLUMN` with a constant default rewrites no row.

**Rollback.** There is no code here to go back from, and a version without this file cannot run
`alembic upgrade head` against a database that has the column (`OPERATIONS.md` §8). The downgrade
drops the column, and with it which people turned web search off themselves.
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
"""How long the migration waits for a table, and so how long requests can stand behind it before it
has the table, until it fails the deploy."""


def upgrade() -> None:
    op.execute(f"SELECT set_config('lock_timeout', '{LOCK_TIMEOUT}', true)")
    op.execute(
        "CREATE TEMPORARY TABLE searched_the_web AS "
        "SELECT DISTINCT user_id FROM credit_ledger WHERE action = 'web_search_call'"
    )
    op.add_column(
        "users",
        sa.Column(
            "web_search_chosen", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.execute("UPDATE users SET web_search_chosen = true WHERE web_search_enabled")
    op.execute(
        "UPDATE users SET web_search_chosen = true FROM searched_the_web "
        "WHERE users.id = searched_the_web.user_id AND NOT users.web_search_enabled"
    )
    op.execute("DROP TABLE searched_the_web")


def downgrade() -> None:
    op.drop_column("users", "web_search_chosen")
