"""Expand: references a student adds themselves, and the fields a citation style asks for

Revision ID: 0098
Revises: 0097
Created: 2026-12-23

**Five columns on `reference_import_records`**: `place`, `edition`, `editors`, `published_on` and
`accessed_on`. `editors` has the shape `authors` has; `published_on` is text because a date may be
known only to its year or month.

**`vendor` may be null**: a reference the student looked up or wrote came from no reference manager.

**Backfilled**: `place` and `edition`, from `raw_metadata` by the names each source uses. Editors
and dates are not: sources write them in shapes SQL cannot read safely, and `raw_metadata` keeps
them.

**Expand-migrate-contract (§30.4).** New columns are nullable or defaulted, and dropping a
`NOT NULL` accepts every row the previous application version writes.

**Renderable offline.** `ALTER TABLE`s and one `UPDATE`.

**Rollback.** The downgrade drops the columns. A reference with no vendor is given `endnote`, the
file-import vendor, which holds no connection, so that no reference is lost.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0098"
down_revision: str | None = "0097"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "reference_import_records"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("place", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("edition", sa.Text(), nullable=True))
    op.add_column(
        _TABLE,
        sa.Column(
            "editors",
            postgresql.JSONB(none_as_null=True),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
    )
    op.add_column(_TABLE, sa.Column("published_on", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("accessed_on", sa.Date(), nullable=True))
    op.alter_column(_TABLE, "vendor", nullable=True)
    op.execute(
        """
        UPDATE reference_import_records SET
            edition = NULLIF(btrim(raw_metadata ->> 'edition'), ''),
            place = COALESCE(
                NULLIF(btrim(raw_metadata ->> 'place'), ''),
                NULLIF(btrim(raw_metadata ->> 'city'), ''),
                NULLIF(btrim(raw_metadata ->> 'place_published'), ''),
                NULLIF(btrim(raw_metadata ->> 'address'), ''),
                NULLIF(btrim(raw_metadata ->> 'location'), '')
            )
        """
    )


def downgrade() -> None:
    op.execute("UPDATE reference_import_records SET vendor = 'endnote' WHERE vendor IS NULL")
    op.alter_column(_TABLE, "vendor", nullable=False)
    for name in ("accessed_on", "published_on", "editors", "edition", "place"):
        op.drop_column(_TABLE, name)
