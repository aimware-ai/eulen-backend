"""`exports.error_reason` holds a stable code instead of English

Revision ID: 0071
Revises: 0070
Created: 2026-12-08

**Why** (founder decision, 2026-12-07). A failed export's `error_reason` was written in English,
and the API returned it as written, so a student reading Eulen in Arabic was told why in English
(§22.1). The application now writes one of four codes, `ExportErrorReason`, which the client words
in the student's language; this converts the rows written before it, so every stored value reads
as a code.

**How each old value maps.** Every sentence any release wrote is matched by what it says, not by
which release wrote it, and the patterns are frozen here rather than imported, so this revision
means the same thing whatever the application later says:

- the item is gone (`The item this export was of no longer exists.`, and the earliest release's
  `document not found` and `Library item not found`): `subject_not_found`;
- §16.4 offers no such export (`… is exported as …`, `… is not offered for …`, `export of … is not
  yet supported`, a deliberation with no synthesis, a message a student sent, a chat answer, a
  citation that could not be verified): `not_exportable`;
- a spreadsheet that cannot be laid out (a cell given twice or off the grid, a tab too large for a
  CSV, an address that is not one): `layout_invalid`;
- `The export could not be rendered.`, and anything else not already a code: `render_failed`,
  which is true of every failed export — it did not render, and can be asked for again.

A value that is already a code is left as it is, so running this over rows the new application
wrote changes nothing. **One statement, and no schema change**: the column stays `text`, so the
previous application version reads a code as it read the English, as an opaque string.

**Rollback.** The downgrade changes nothing: the previous release serves any string, and which
English sentence a code replaced was not kept, so restoring one would be inventing it.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0071"
down_revision: str | None = "0070"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE exports
        SET error_reason = CASE
            WHEN error_reason IN (
                'The item this export was of no longer exists.',
                'document not found',
                'Library item not found'
            ) THEN 'subject_not_found'
            WHEN error_reason LIKE '% is exported as %'
                OR error_reason LIKE '% is not offered for %'
                OR error_reason LIKE 'export of % is not yet supported'
                OR error_reason = 'this deliberation has no synthesis yet'
                OR error_reason = 'only a report is exported, not a message a student sent'
                OR error_reason = 'a chat answer stays in the conversation and is not exported'
                OR error_reason LIKE 'a citation in this document could not be verified%'
                THEN 'not_exportable'
            WHEN error_reason LIKE 'the cell % is given twice'
                OR error_reason LIKE 'the cell address % is not on the spreadsheet'
                OR error_reason LIKE 'this tab lays out % rows to column %'
                OR error_reason LIKE '% is not an A1 cell address'
                OR error_reason LIKE '% is outside the spreadsheet grid'
                THEN 'layout_invalid'
            ELSE 'render_failed'
        END
        WHERE error_reason IS NOT NULL
          AND error_reason NOT IN (
              'subject_not_found', 'not_exportable', 'layout_invalid', 'render_failed'
          )
        """
    )


def downgrade() -> None:
    """Nothing to undo: see the module's rollback note."""
