"""One upload per student per file, enforced: reconcile the duplicates, then constrain them

Revision ID: 0030
Revises: 0029
Created: 2026-10-13

**The invariant.** "Has this student already uploaded these bytes" is keyed on the file's SHA-256
(§32.22), and it was answered by a *read followed by a write*: two simultaneous `POST`s for one
file both read "no" and both inserted. That is two `library_items`, two ingestions, two OCR bills
and two embedding runs for bytes the student already holds — and the same shape at the other door,
`attachments`, which shares both the verb and the content address.

This revision makes the duplicate impossible — a partial unique index on
`(user_id, sha256)` for `library_items` and on `(owner_user_id, sha256)` for `attachments`, both
`WHERE sha256 IS NOT NULL` because only an upload has a digest — and **first reconciles the rows
written before it**, which is what the index cannot be created over otherwise.

**Atomic.** Alembic runs this file in one transaction, so a reconciliation that fails part-way
leaves the database exactly as it was. The index creation is last: if the reconciliation missed a
single group the migration fails loudly rather than leaving the invariant half-kept.

**The reconciliation keeps identities rather than choosing between them.** A duplicate is one file
ingested twice, and the two rows are *not* interchangeable: each id is the `corpus_documents.id`
its chunks, vectors, page images, OCR checkpoint and Groff-read references hang off, and each may
be cited by a released answer, bookmarked, pinned from, or named as an export subject. So nothing
is deleted except the redundant *Library entry*, and the losing document is **hidden, not
destroyed** (`deleted_at`, migration 0029): its rows all stay, every `message_citations` and
`document_citations` pointer to its chunks keeps resolving, and its references survive. What
disappears is only the student's second Library entry for the same file.

Winner, deterministically: **a row that is not `failed`** (a retriable failure is the row the
upload path itself would reuse), then the oldest, then the smallest id. A `failed` duplicate loses
to a live one because the student's usable document is the one to keep.

What is carried across before the losing entry goes:

- `tags` — the **union** of the group's, so no annotation is discarded;
- `note` — kept where the winner has one, otherwise taken from the newest duplicate that did, the
  one column that cannot hold two values for one file;
- `message_attachments` — repointed to the surviving attachment, deleting only the rows a message
  already holds for it (the primary key is `(message_id, attachment_id)`);
- `library_items.bookmarked_document_id` / `source_document_id` and
  `exports.subject_id` — repointed at the surviving document, so a bookmark, a pin and a
  finished export keep naming a document that exists.

The rollback drops the two indexes and restores 0029's plain `(user_id, sha256)` index. It does
**not** resurrect the reconciled entries: their documents are hidden and their item rows are gone,
and re-pointing them at nothing would recreate the defect — migration 0024's own reasoning for
leaving nulled pointers nulled.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOT_UPLOAD_KEYS = sa.text("sha256 IS NOT NULL")
"""The partial predicate both indexes carry: only an upload has a content address."""

_LIBRARY_DUPLICATES = sa.text(
    """
    SELECT user_id,
           sha256,
           (array_agg(id ORDER BY (ingest_status = 'failed'), created_at, id))[1] AS survivor,
           array_agg(id ORDER BY (ingest_status = 'failed'), created_at, id) AS ids
      FROM library_items
     WHERE sha256 IS NOT NULL
     GROUP BY user_id, sha256
    HAVING count(*) > 1
    """
)

_ATTACHMENT_DUPLICATES = sa.text(
    """
    SELECT owner_user_id,
           sha256,
           (array_agg(id ORDER BY (ingest_status = 'failed'), created_at, id))[1] AS survivor,
           array_agg(id ORDER BY (ingest_status = 'failed'), created_at, id) AS ids
      FROM attachments
     WHERE sha256 IS NOT NULL
     GROUP BY owner_user_id, sha256
    HAVING count(*) > 1
    """
)

_MERGE_TAGS = sa.text(
    """
    UPDATE library_items AS survivor
       SET tags = COALESCE((
             SELECT array_agg(DISTINCT tag ORDER BY tag)
               FROM library_items AS grouped, unnest(grouped.tags) AS tag
              WHERE grouped.id = ANY(:ids)
           ), ARRAY[]::text[])
     WHERE survivor.id = :survivor
    """
)
"""The union of the group's tags.

`ARRAY[]::text[]` rather than the default, because `array_agg` over no rows is NULL and the
column is `NOT NULL` — a group whose entries were all untagged must end untagged, not broken."""

_MERGE_NOTE = sa.text(
    """
    UPDATE library_items AS survivor
       SET note = COALESCE(survivor.note, (
             SELECT duplicate.note
               FROM library_items AS duplicate
              WHERE duplicate.id = ANY(:ids)
                AND duplicate.note IS NOT NULL
              ORDER BY duplicate.created_at DESC
              LIMIT 1
           ))
     WHERE survivor.id = :survivor
    """
)

_REPOINT = (
    sa.text(
        "UPDATE library_items SET bookmarked_document_id = :survivor "
        "WHERE bookmarked_document_id = :duplicate"
    ),
    sa.text(
        "UPDATE library_items SET source_document_id = :survivor "
        "WHERE source_document_id = :duplicate"
    ),
    sa.text(
        "UPDATE exports SET subject_id = :survivor "
        "WHERE subject_kind = 'library_item' AND subject_id = :duplicate"
    ),
)

_HIDE_DOCUMENT = sa.text(
    "UPDATE corpus_documents SET deleted_at = now() WHERE id = :duplicate AND deleted_at IS NULL"
)

_REPOINT_MESSAGE_ATTACHMENT = sa.text(
    """
    UPDATE message_attachments
       SET attachment_id = :survivor
     WHERE attachment_id = :duplicate
       AND NOT EXISTS (
             SELECT 1
               FROM message_attachments AS clash
              WHERE clash.message_id = message_attachments.message_id
                AND clash.attachment_id = :survivor
           )
    """
)
"""Repoint a message's row at the surviving attachment — unless it already carries it.

`pk_message_attachments` is `(message_id, attachment_id)`, so a message that somehow carried both
duplicates would take a primary-key violation from a blind update. Those rows are removed by the
statement after it, which leaves such a message carrying the survivor exactly once."""

_DELETE_MESSAGE_ATTACHMENT = sa.text(
    "DELETE FROM message_attachments WHERE attachment_id = :duplicate"
)


def upgrade() -> None:
    connection = op.get_bind()
    _reconcile_library_uploads(connection)
    _reconcile_attachments(connection)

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


def _reconcile_library_uploads(connection: Connection) -> None:
    """One live Library entry per student per file; every other entry folded into it."""
    for row in connection.execute(_LIBRARY_DUPLICATES).all():
        group = _Group.survivor_and_duplicates(row)
        connection.execute(_MERGE_TAGS, group.statement_parameters)
        connection.execute(_MERGE_NOTE, group.statement_parameters)
        for duplicate in group.duplicates:
            parameters: dict[str, Any] = {"survivor": group.survivor, "duplicate": duplicate}
            for statement in _REPOINT:
                connection.execute(statement, parameters)
            connection.execute(_HIDE_DOCUMENT, parameters)
            connection.execute(
                sa.text("DELETE FROM library_items WHERE id = :duplicate"), parameters
            )


def _reconcile_attachments(connection: Connection) -> None:
    """One live attachment per student per file, with the messages that carried it repointed."""
    for row in connection.execute(_ATTACHMENT_DUPLICATES).all():
        group = _Group.survivor_and_duplicates(row)
        for duplicate in group.duplicates:
            parameters: dict[str, Any] = {"survivor": group.survivor, "duplicate": duplicate}
            connection.execute(_REPOINT_MESSAGE_ATTACHMENT, parameters)
            connection.execute(_DELETE_MESSAGE_ATTACHMENT, parameters)
            connection.execute(_HIDE_DOCUMENT, parameters)
            connection.execute(sa.text("DELETE FROM attachments WHERE id = :duplicate"), parameters)


class _Group:
    """One duplicate group's survivor and the duplicates folded into it."""

    __slots__ = ("duplicates", "survivor")

    def __init__(self, survivor: Any, duplicates: Sequence[Any]) -> None:
        self.survivor = survivor
        self.duplicates = tuple(duplicates)

    @classmethod
    def survivor_and_duplicates(cls, row: Any) -> _Group:
        """The group the query returned, with the survivor removed from its own duplicate list."""
        duplicates = tuple(identifier for identifier in row.ids if identifier != row.survivor)
        return cls(survivor=row.survivor, duplicates=duplicates)

    @property
    def statement_parameters(self) -> dict[str, Any]:
        return {"survivor": self.survivor, "ids": [self.survivor, *self.duplicates]}


def downgrade() -> None:
    op.drop_index("uq_attachments_owner_user_id_sha256", table_name="attachments")
    op.drop_index("uq_library_items_user_upload_sha256", table_name="library_items")
    op.create_index("ix_library_items_user_id_sha256", "library_items", ["user_id", "sha256"])
