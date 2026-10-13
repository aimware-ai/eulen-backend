"""One upload per student per file, enforced: reconcile the duplicates, then constrain them

Revision ID: 0030
Revises: 0029
Created: 2026-10-13

**The invariant.** "Has this student already uploaded these bytes" is keyed on the file's SHA-256
(§32.22), and it was answered by a *read followed by a write*: two simultaneous `POST`s for one
file both read "no" and both inserted. That is two `library_items`, two ingestions, two OCR bills
and two embedding runs for bytes the student already holds — and the same shape at the other door,
`attachments`, which shares both the verb and the content address.

This revision makes the duplicate impossible — a partial unique index on `(user_id, sha256)` for
`library_items` and on `(owner_user_id, sha256)` for `attachments`, both `WHERE sha256 IS NOT NULL`
because only an upload has a digest — and **first reconciles the rows written before it**, which is
what the index cannot be created over otherwise.

**Atomic, and renderable offline.** Alembic runs this file in one transaction, so a reconciliation
that fails part-way leaves the database exactly as it was. The reconciliation is **set-based SQL
through `op.execute`** rather than a Python loop over `op.get_bind()`: a loop needs a live
connection to read the groups, so `alembic upgrade --sql` — the pass a reviewer reads before
anything runs (§30.4) — would fail part-way through the chain with `AttributeError: 'NoneType'
object has no attribute 'all'`, which is exactly the review meant to catch an unsafe migration. The
index creation stays last: if the reconciliation missed a single group it aborts the migration
rather than leaving the rule half-kept.

**The reconciliation keeps identities rather than choosing between them.** A duplicate is one file
ingested twice, and the two rows are *not* interchangeable: each id is the `corpus_documents.id`
its chunks, vectors, page images, OCR checkpoint and Groff-read references hang off, and each may
be cited by a released answer, bookmarked, pinned from, or named as an export subject. So nothing is
deleted except the redundant *Library entry*, and the losing document is **hidden, not destroyed**
(`deleted_at`, migration 0029): its rows all stay, every `message_citations` and
`document_citations` pointer to its chunks keeps resolving, and its references survive. What
disappears is only the student's second Library entry for the same file.

Winner, deterministically: **a row that is not `failed`** (a retriable failure is the row the upload
path itself would reuse), then the oldest, then the smallest id. A `failed` duplicate loses to a
live one because the student's usable document is the one to keep.

What is carried across before the losing entry goes:

- `tags` — the **union** of the group's, so no annotation is discarded;
- `note` — kept where the winner has one, otherwise the newest note in the group, the one column
  that cannot hold two values for one file;
- `message_attachments` — repointed to the surviving attachment, deleting only the rows a message
  already holds for it (the primary key is `(message_id, attachment_id)`);
- `library_items.bookmarked_document_id` / `source_document_id` and `exports.subject_id` —
  repointed at the surviving document, so a bookmark, a pin and a finished export keep naming a
  document that exists.

The rollback drops the two indexes and restores 0029's plain `(user_id, sha256)` index. It does
**not** resurrect the reconciled entries: their documents are hidden and their item rows are gone,
and re-pointing them at nothing would recreate the defect — migration 0024's own reasoning for
leaving nulled pointers nulled.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOT_UPLOAD_KEYS = sa.text("sha256 IS NOT NULL")
"""The partial predicate both indexes carry: only an upload has a content address."""

_LIBRARY_PAIRS = """
WITH ranked AS (
    SELECT id,
           user_id,
           sha256,
           row_number() OVER (
               PARTITION BY user_id, sha256
               ORDER BY (ingest_status = 'failed'), created_at, id
           ) AS position
      FROM library_items
     WHERE sha256 IS NOT NULL
),
pairs AS (
    SELECT duplicate.id AS duplicate_id, survivor.id AS survivor_id
      FROM ranked AS duplicate
      JOIN ranked AS survivor
        ON survivor.user_id = duplicate.user_id
       AND survivor.sha256 = duplicate.sha256
       AND survivor.position = 1
     WHERE duplicate.position > 1
)
"""
"""The winner of every duplicated upload, and what it replaces.

The ranking rule is **one definition, repeated by each statement below**, because a CTE does not
survive from one statement to the next — and repeating it is what keeps the winner the same in the
tag merge, the note merge, the repointing and the delete. Recomputing it is safe: nothing these
statements change is a column the ranking reads.
"""

_ATTACHMENT_PAIRS = """
WITH ranked AS (
    SELECT id,
           owner_user_id,
           sha256,
           row_number() OVER (
               PARTITION BY owner_user_id, sha256
               ORDER BY (ingest_status = 'failed'), created_at, id
           ) AS position
      FROM attachments
     WHERE sha256 IS NOT NULL
),
pairs AS (
    SELECT duplicate.id AS duplicate_id, survivor.id AS survivor_id
      FROM ranked AS duplicate
      JOIN ranked AS survivor
        ON survivor.owner_user_id = duplicate.owner_user_id
       AND survivor.sha256 = duplicate.sha256
       AND survivor.position = 1
     WHERE duplicate.position > 1
)
"""

_LIBRARY_RECONCILIATION: tuple[sa.TextClause, ...] = (
    # One entry's annotations become the other's, so nothing the student wrote is discarded: the
    # union of the group's tags, and the newest note where the winner has none of its own.
    sa.text(
        _LIBRARY_PAIRS
        + """
UPDATE library_items AS winner
   SET tags = COALESCE(merged.tags, ARRAY[]::text[])
  FROM (
        SELECT pairs.survivor_id,
               array_agg(DISTINCT expansion.tag ORDER BY expansion.tag) AS tags
          FROM pairs
          JOIN library_items AS grouped
            ON grouped.id = pairs.survivor_id OR grouped.id = pairs.duplicate_id
          CROSS JOIN LATERAL unnest(grouped.tags) AS expansion(tag)
         GROUP BY pairs.survivor_id
       ) AS merged
 WHERE winner.id = merged.survivor_id
"""
    ),
    sa.text(
        _LIBRARY_PAIRS
        + """
UPDATE library_items AS winner
   SET note = COALESCE(winner.note, merged.note)
  FROM (
        SELECT pairs.survivor_id,
               (array_agg(grouped.note ORDER BY grouped.created_at DESC)
                 FILTER (WHERE grouped.note IS NOT NULL))[1] AS note
          FROM pairs
          JOIN library_items AS grouped
            ON grouped.id = pairs.survivor_id OR grouped.id = pairs.duplicate_id
         GROUP BY pairs.survivor_id
       ) AS merged
 WHERE winner.id = merged.survivor_id
"""
    ),
    # Anything that named the losing identity now names the surviving one: a bookmark, a pinned
    # passage's provenance, and a finished export's subject.
    sa.text(
        _LIBRARY_PAIRS
        + """
UPDATE library_items AS pointing
   SET bookmarked_document_id = pairs.survivor_id
  FROM pairs
 WHERE pointing.bookmarked_document_id = pairs.duplicate_id
"""
    ),
    sa.text(
        _LIBRARY_PAIRS
        + """
UPDATE library_items AS pointing
   SET source_document_id = pairs.survivor_id
  FROM pairs
 WHERE pointing.source_document_id = pairs.duplicate_id
"""
    ),
    sa.text(
        _LIBRARY_PAIRS
        + """
UPDATE exports
   SET subject_id = pairs.survivor_id
  FROM pairs
 WHERE exports.subject_kind = 'library_item'
   AND exports.subject_id = pairs.duplicate_id
"""
    ),
    # **Hidden, not destroyed**: the losing document keeps its chunks, so every citation pointing at
    # them still resolves, and an erasure is still the only thing that removes them (§16.1).
    sa.text(
        _LIBRARY_PAIRS
        + """
UPDATE corpus_documents AS document
   SET deleted_at = now()
  FROM pairs
 WHERE document.id = pairs.duplicate_id
   AND document.deleted_at IS NULL
"""
    ),
    # Last, because every statement above recomputes `pairs` from `library_items`.
    sa.text(
        _LIBRARY_PAIRS
        + """
DELETE FROM library_items
 WHERE id IN (SELECT duplicate_id FROM pairs)
"""
    ),
)

_ATTACHMENT_RECONCILIATION: tuple[sa.TextClause, ...] = (
    # A message that carried the losing row carries the surviving one instead — except where it
    # already does, because `pk_message_attachments` is `(message_id, attachment_id)` and a blind
    # update would take a primary-key violation. Those rows are removed by the next statement, which
    # leaves such a message carrying the survivor exactly once.
    sa.text(
        _ATTACHMENT_PAIRS
        + """
UPDATE message_attachments
   SET attachment_id = pairs.survivor_id
  FROM pairs
 WHERE message_attachments.attachment_id = pairs.duplicate_id
   AND NOT EXISTS (
         SELECT 1
           FROM message_attachments AS clash
          WHERE clash.message_id = message_attachments.message_id
            AND clash.attachment_id = pairs.survivor_id
       )
"""
    ),
    sa.text(
        _ATTACHMENT_PAIRS
        + """
DELETE FROM message_attachments
 USING pairs
 WHERE message_attachments.attachment_id = pairs.duplicate_id
"""
    ),
    sa.text(
        _ATTACHMENT_PAIRS
        + """
UPDATE corpus_documents AS document
   SET deleted_at = now()
  FROM pairs
 WHERE document.id = pairs.duplicate_id
   AND document.deleted_at IS NULL
"""
    ),
    sa.text(
        _ATTACHMENT_PAIRS
        + """
DELETE FROM attachments
 WHERE id IN (SELECT duplicate_id FROM pairs)
"""
    ),
)


def upgrade() -> None:
    for statement in (*_LIBRARY_RECONCILIATION, *_ATTACHMENT_RECONCILIATION):
        op.execute(statement)

    # The invariant goes on last, and only once there is nothing left for it to refuse: a unique
    # index is created over the existing rows, so a group this reconciliation missed would abort
    # the migration rather than leave the rule half-kept.
    op.drop_index("ix_library_items_user_id_sha256", table_name="library_items")
    op.create_index(
        "uq_library_items_user_upload_sha256",
        "library_items",
        ["user_id", "sha256"],
        unique=True,
        postgresql_where=_NOT_UPLOAD_KEYS,
    )
    op.create_index(
        "uq_attachments_owner_user_id_sha256",
        "attachments",
        ["owner_user_id", "sha256"],
        unique=True,
        postgresql_where=_NOT_UPLOAD_KEYS,
    )


def downgrade() -> None:
    op.drop_index("uq_attachments_owner_user_id_sha256", table_name="attachments")
    op.drop_index("uq_library_items_user_upload_sha256", table_name="library_items")
    op.create_index("ix_library_items_user_id_sha256", "library_items", ["user_id", "sha256"])
