"""Expand: `source_records.title` and `corpus_documents.stated_dois`

Revision ID: 0120
Revises: 0119
Created: 2027-01-01

**An uploaded PDF does not say which paper it is** (§32.167). Its opening pages usually print the
paper's DOI, and sometimes another paper's, so a file is taken for a retracted paper only where that
paper's title stands over it too. `stated_dois` holds the DOIs, and `title` is the title of a
retracted work, which no row held. Null is a file nobody has looked at, and a work whose title
nobody has asked for.

**A release ahead of the code that needs it**, for the reason 0117 gives: only `api` runs
migrations, and code that maps the columns could start before it had run and fail on every document
and every record. So this release changes no code.

**The locks.** Each `ADD COLUMN` takes `ACCESS EXCLUSIVE` on its table, and both are kept until the
migration commits. Neither rewrites or reads a row. `source_records` comes first because a turn
reads the two in that order in one transaction. After `LOCK_TIMEOUT` the migration gives up and
fails the deploy, changing nothing.

**Expand-only (§30.4).** The previous version neither reads nor writes the columns. The downgrade
drops them. Both are found again by the code that fills them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0120"
down_revision: str | None = "0119"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"
"""How long the migration waits for each lock, and so how long requests can stand behind it."""


def upgrade() -> None:
    op.execute(f"SELECT set_config('lock_timeout', '{LOCK_TIMEOUT}', true)")
    op.add_column("source_records", sa.Column("title", sa.Text(), nullable=True))
    op.add_column(
        "corpus_documents", sa.Column("stated_dois", postgresql.ARRAY(sa.Text()), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("corpus_documents", "stated_dois")
    op.drop_column("source_records", "title")
