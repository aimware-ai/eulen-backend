"""Expand: a reference's volume, issue, pages and publisher

Revision ID: 0096
Revises: 0095
Created: 2026-12-23

**Four columns on `reference_import_records`**: `volume`, `issue`, `pages` and `publisher`. An
import kept them only inside `raw_metadata`, which the BibTeX and RIS exports do not read, so every
exported article lost them.

**Backfilled from `raw_metadata`**, by the names each source uses: Zotero's and Mendeley's `issue`,
BibTeX's and RIS's `number`, and RIS's `start_page` and `end_page`. A book's, thesis's or report's
RIS `SP` alone is its page count and is left out. EndNote XML records keep nulls: the importer never
read these fields, so nothing was kept to fill them from.

**Expand-migrate-contract (§30.4).** New nullable columns: the previous application version neither
reads nor writes them.

**Renderable offline.** One `ALTER TABLE` per column and one `UPDATE`.

**Rollback.** The downgrade drops the four columns; `raw_metadata` still holds what was imported.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0096"
down_revision: str | None = "0095"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("volume", "issue", "pages", "publisher")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column("reference_import_records", sa.Column(name, sa.Text(), nullable=True))
    op.execute(
        """
        UPDATE reference_import_records SET
            volume = NULLIF(btrim(raw_metadata ->> 'volume'), ''),
            issue = COALESCE(
                NULLIF(btrim(raw_metadata ->> 'number'), ''),
                NULLIF(btrim(raw_metadata ->> 'issue'), '')
            ),
            publisher = NULLIF(btrim(raw_metadata ->> 'publisher'), ''),
            pages = NULLIF(btrim(regexp_replace(
                COALESCE(
                    NULLIF(btrim(raw_metadata ->> 'pages'), ''),
                    CASE
                        WHEN raw_metadata ->> 'end_page' <> raw_metadata ->> 'start_page'
                        THEN (raw_metadata ->> 'start_page') || '-' || (raw_metadata ->> 'end_page')
                        WHEN raw_metadata ->> 'end_page' = raw_metadata ->> 'start_page'
                            OR COALESCE(raw_metadata ->> 'type_of_reference', '')
                                NOT IN ('BOOK', 'THES', 'RPRT')
                        THEN raw_metadata ->> 'start_page'
                    END
                ),
                '\\s*(-+|[\u2013\u2014\u2212])\\s*', '-', 'g'
            ), ' -'), '')
        """
    )


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("reference_import_records", name)
