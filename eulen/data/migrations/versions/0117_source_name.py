"""Expand: `corpus_documents.source_name`, and no pending list on `source_records.external_ids`

Revision ID: 0117
Revises: 0116
Created: 2026-12-31

**A stored paper does not say which paper it is.** Its id is a hash of one identifier (0042), so a
passage an earlier answer cited cannot be checked against the retractions learnt since (§32.163).
`source_name` holds that identifier, `doi:…` or another scheme's, or `url:…` for a web page; every
other name of the paper is in `source_records`. Null is a document with none kept: a book, a
student's own file, or one stored before.

**The index is written at once.** With `fastupdate`, Postgres keeps what is written to a GIN index
in a list that every search reads through, up to 4 MB of it, until a vacuum or the write that fills
it files it all. Turns search this index and seldom write to it, so the write pays instead.

**A release ahead of the code that needs it**, for the reason 0113 gives: only `api` runs
migrations, and code that maps the column could start before it had run and fail on every document.
So this release changes no code, and 0118 names the documents that are stored by then.

**The locks.** `ALTER INDEX` takes `ACCESS EXCLUSIVE` on the index, which stops whoever plans a
query on `source_records`, and `ADD COLUMN` takes it on `corpus_documents`; both are kept until the
migration commits. Neither rewrites or reads a row. The index comes first because a turn reads the
two tables in that order in one transaction, so neither can wait for the other in a ring. After
`LOCK_TIMEOUT` the migration gives up and fails the deploy, changing nothing.

**`gin_clean_pending_list` files what is already in the list**, because `ALTER INDEX` leaves it:
once before the lock, for all there is, and once under it, for what came in between.

**Expand-only (§30.4).** The previous version neither reads nor writes the column, and the index
answers the same. The downgrade drops the names, which 0118 finds again for most documents, and
restores the list.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0117"
down_revision: str | None = "0116"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT = "5s"
"""How long the migration waits for each lock, and so how long requests can stand behind it."""

FILE_PENDING = "SELECT gin_clean_pending_list('ix_source_records_external_ids')"


def upgrade() -> None:
    op.execute(f"SELECT set_config('lock_timeout', '{LOCK_TIMEOUT}', true)")
    op.execute(FILE_PENDING)
    op.execute("ALTER INDEX ix_source_records_external_ids SET (fastupdate = off)")
    op.execute(FILE_PENDING)
    op.add_column("corpus_documents", sa.Column("source_name", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("ALTER INDEX ix_source_records_external_ids RESET (fastupdate)")
    op.drop_column("corpus_documents", "source_name")
