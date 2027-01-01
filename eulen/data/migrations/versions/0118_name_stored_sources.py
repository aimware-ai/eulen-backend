"""Name the outside sources stored before `corpus_documents.source_name` was written

Revision ID: 0118
Revises: 0117
Created: 2026-12-31

**The second half of 0117.** The code beside this migration names each paper and web page as it is
stored, and checks one by that name when it is used again (§32.164). This names those already
stored.

**Exact, and only where the identifier is still held.** A document's id is a UUIDv5 of its
identifier (0042), so every identifier in `source_records` and address in `web_cache` is hashed
again, and the document whose id it is takes it as its name. Nothing is guessed. What stays null is
a source whose identifier was never catalogued, or whose page has left the cache; it is named the
next time it is found, and is not checked until then.

**A student's own documents are left alone.** They belong to somebody (`owner_user_id`) and no
outside source gave them.

**It waits for nobody, and nobody waits for it in a ring.** It changes one nullable column that no
index and no key covers, so new chunks can be stored beside it. A row another writer holds is
passed over (`SKIP LOCKED`), and is named when it is next found. A turn that rewrites a document
named here waits until this commits.

**Expand-only (§30.4).** The previous version does not read the column. The downgrade changes
nothing: 0117's drops the column with every name in it.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0118"
down_revision: str | None = "0117"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DOCUMENT_NAMESPACE = uuid.UUID("6f4d1f2c-9c1e-5c3a-9b7e-7a1d0c5e8f42")
"""`external.models.DOCUMENT_NAMESPACE`, as it was when this migration was written."""

BATCH = 1000

NAMES = """
    SELECT 'doi:' || doi FROM source_records WHERE doi IS NOT NULL
    UNION ALL
    SELECT CASE WHEN jsonb_typeof(held.value) = 'string'
                THEN held.key || ':' || (held.value #>> '{}') ELSE held.key END
    FROM source_records, jsonb_each(external_ids) AS held
    UNION ALL
    SELECT 'url:' || url FROM web_cache
"""
"""Every identifier a source could have been stored under. `external_ids` holds each scheme's latest
value, and every name the work has had as a key of its own (`external.models.SourceRecord`)."""


def upgrade() -> None:
    if context.is_offline_mode():
        # A script cannot read rows, so it cannot hash identifiers (0042).
        op.execute(
            "-- 0118: stored sources are named when this migration runs online; "
            "otherwise each is named the next time it is found"
        )
        return
    connection = op.get_bind()
    unnamed = set(
        connection.scalars(
            sa.text(
                "SELECT id FROM corpus_documents WHERE source_name IS NULL "
                "AND owner_user_id IS NULL AND kind IN ('paper', 'web')"
            )
        )
    )
    if not unnamed:
        return
    names: dict[uuid.UUID, str] = {}
    known = connection.scalars(sa.text(NAMES), execution_options={"yield_per": BATCH})
    for name in known:
        document_id = uuid.uuid5(DOCUMENT_NAMESPACE, name.strip().casefold())
        if document_id in unnamed:
            names[document_id] = name
    # Read to its end, the query still holds its tables open until the transaction ends, and a later
    # migration in the same run could not alter them.
    op.execute("CLOSE ALL")
    give = sa.text(
        """
        UPDATE corpus_documents AS document SET source_name = given.name
        FROM unnest(:ids, :names) AS given (id, name)
        WHERE document.id = given.id AND document.id IN (
            SELECT id FROM corpus_documents
            WHERE id = ANY(:ids) AND source_name IS NULL
            FOR NO KEY UPDATE SKIP LOCKED
        )
        """
    ).bindparams(
        sa.bindparam("ids", type_=postgresql.ARRAY(postgresql.UUID(as_uuid=True))),
        sa.bindparam("names", type_=postgresql.ARRAY(sa.Text())),
    )
    found = list(names.items())
    for start in range(0, len(found), BATCH):
        some = found[start : start + BATCH]
        connection.execute(
            give, {"ids": [each for each, _ in some], "names": [name for _, name in some]}
        )


def downgrade() -> None:
    """Nothing to undo: 0117's downgrade drops the column."""
