"""Record on a paper whether it is a preprint, so every rung describes it as one

Revision ID: 0042
Revises: 0041
Created: 2026-10-18

**Expand-only** (§30.4). One column on `corpus_documents`, not null with a constant default, so
Postgres adds it without rewriting the table and the previous application version runs
unchanged against this schema: it never reads the column, and every insert it makes takes the
default.

**Why a column.** §22.4's rule is that a passage says what it is before the model writes about
it, and `corpus_documents` disclosure follows the *document* (`sources.disclosure_for`). A
preprint was recognised only while an academic rung was fetching it, from the identifier the
candidate arrived with, and that identifier is not kept: a document's id is a UUIDv5 of it, which
cannot be turned back. So the same paper read "a preprint, not peer reviewed" when found by an
academic rung and "peer-reviewed or preprint literature" when the personal-material rung served
it from a student's Library. The decision is now made once, where the document is written, and
stored.

**Backfill, exact where the identity is still known.** Two populations can be recognised without
guessing, and both are, with the same closed list of preprint servers `external.preprints`
holds (frozen here, as a migration's logic must be):

- a paper an academic rung materialised has `source_records` beside it holding the DOI or
  external ids its id was derived from, so the id is recomputed (UUIDv5 over the canonical
  identifier, as `external.models.document_identity` does) and the document flagged;
- a student's imported reference has its DOI on `reference_import_records`, reached through
  `library_items`.

Any other paper stays false, which reads "not known to be a preprint" - the generic description,
which is still true - and is brought up to date the next time the source is met
(`external.materialise`). Nothing is guessed from a title or a venue.

The rollback drops the column. It is derived from identifiers and is recomputed by the code that
writes a paper.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DOCUMENT_NAMESPACE = uuid.UUID("6f4d1f2c-9c1e-5c3a-9b7e-7a1d0c5e8f42")
"""`external.models.DOCUMENT_NAMESPACE`, as it was when this migration was written."""

PREPRINT_DOI = (
    r"^10\.(48550|2139|21203|20944|26434|31223|31219|36227|64898|31234|31235|35542|31224"
    r"|31730|31222|31228|31237|31221|22541)/"
    r"|^10\.1101/([0-9]{4}\.[0-9]{2}\.[0-9]{2}\.|[0-9]{6}$)"
)
"""A DOI under the prefix of a preprint server (`external.preprints`), as a Postgres regular
expression over the canonical, lower-cased DOI `source_records` and the import store hold."""

BATCH = 1000


def upgrade() -> None:
    op.add_column(
        "corpus_documents",
        sa.Column("preprint", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    if context.is_offline_mode():
        # A script cannot read rows, so it cannot recompute identities: reviewing the SQL is not
        # running the migration. The backfill happens when it is run online; a document it did
        # not reach is described generically until the source is met again.
        op.execute(
            "-- 0042: existing preprints are flagged when this migration runs online; "
            "otherwise each is flagged the next time its source is retrieved"
        )
        return
    connection = op.get_bind()

    # A student's imported reference: the document and the library item share an id, and the item
    # points at the record that holds the DOI.
    connection.execute(
        sa.text(
            """
            UPDATE corpus_documents AS document SET preprint = true
            FROM library_items AS item
            JOIN reference_import_records AS record ON record.id = item.source_record_id
            WHERE item.id = document.id
              AND document.kind = 'paper'
              AND record.doi ~ :pattern
            """
        ),
        {"pattern": PREPRINT_DOI},
    )

    # A paper an academic rung materialised: the id is a hash of the canonical identifier, so it
    # is recomputed from the identifiers the credibility store kept (`CredibilitySignals.key`:
    # the DOI, else the first external identifier by scheme).
    known = connection.execute(
        sa.text(
            """
            SELECT doi, external_ids FROM source_records
            WHERE doi ~ :pattern OR (doi IS NULL AND external_ids ->> 'arxiv' IS NOT NULL)
            """
        ),
        {"pattern": PREPRINT_DOI},
    )
    identities: list[uuid.UUID] = []
    for doi, external_ids in known:
        if doi:
            key = f"doi:{doi}"
        else:
            held = {scheme: value for scheme, value in (external_ids or {}).items() if value}
            if min(held, default="") != "arxiv":
                continue
            key = f"arxiv:{held['arxiv']}"
        identities.append(uuid.uuid5(DOCUMENT_NAMESPACE, key.strip().casefold()))

    flag = sa.text(
        "UPDATE corpus_documents SET preprint = true WHERE kind = 'paper' AND id = ANY(:ids)"
    ).bindparams(sa.bindparam("ids", type_=postgresql.ARRAY(postgresql.UUID(as_uuid=True))))
    for start in range(0, len(identities), BATCH):
        connection.execute(flag, {"ids": identities[start : start + BATCH]})


def downgrade() -> None:
    op.drop_column("corpus_documents", "preprint")
