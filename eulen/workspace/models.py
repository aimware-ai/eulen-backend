"""The workspace schema of §4.2: `library_items`, `reading_positions`, `page_reads`,
`reference_import_records`, `reference_manager_connections`, `reference_file_imports`,
`documents`, `document_revisions`, `document_citations`, `card_sets`, `cards`,
`card_schedules`, `exports` (§16.1–§16.4).

**`reference_import_records`, not `source_records`.** `eulen/knowledge/external/models.py`
already owns a `source_records` table — a shared, DOI-keyed cache of credibility and
retraction signals for the retrieval hierarchy (§10.7, §32.40), global across every
student. What this module needs is the opposite shape: one *student's own* imported
bibliographic entry, with their own dedup rule and nothing shared across accounts. Same
English word, two different tables, so the name here is deliberately not the same one.

**Library items are `corpus_documents`, and the identity is the same alias `attachments`
already uses** (§16.1, `eulen/chat/attachments.py`). A Library item that owns its own
content — an upload, a passage pinned out of a chat answer, or a reference-manager
import — carries `library_items.id == corpus_documents.id`, exactly the pattern
`Attachment.id` already establishes, and for the same reason: `knowledge/library.py`'s
personal-material rung resolves a scope identifier straight to a document id, and this is
what makes that resolution correct without a lookup table. No `ForeignKeyConstraint`
enforces the alias, for the reason `attachments` carries none either — the row can exist
before ingestion has written the corpus document it names.

**A bookmark is the one kind that is not its own corpus document.** Bookmarking a source
that already exists in the corpus — a book-library chapter, a cached web page, another
student's nothing (there is no such thing; a bookmark only ever names a document this
student can already see) — must never duplicate licensed content into a second, personally
owned copy (`corpus_documents.licence_cleared_at`, §10.3.1). So `bookmarked_document_id`
points at the *existing* document, `library_items.id` is its own identity, and scoping a
turn to a bookmarked source is `scope: {kind: library_item, ids: [the item's id]}`, which
retrieval resolves to the document it points at (`knowledge/library.resolve_scope`) — the
same identifier the student sees for every kind of item. The document's own id still works.

**A pinned passage does duplicate content, deliberately narrowly.** Pinning a specific
quoted citation out of a chat answer copies only that excerpt — never the whole source —
into a new personal `corpus_documents` row of kind `user_upload`, owned by the student who
pinned it. `source_document_id`/`source_chunk_id` record where it came from without
granting access to anything beyond the words the student already saw and chose to keep.

**Reference-manager import is metadata, not a file sync** (§16.1, §32.53). Zotero and
Mendeley's OAuth APIs and EndNote's `.ris`/`.bib`/`.xml` export are all bibliographic
interchange formats — title, authors, year, DOI, venue, abstract — and none of the three
mechanisms named in §32.53 is a request to also fetch and store a vendor's attached PDF.
`reference_import_records.raw_metadata` keeps the imported record in full so BibTeX/RIS export is
faithful to what was actually imported, and the small set of normalised columns beside it
(`doi`, `normalised_title`, `year`) is what makes "deduplicated by DOI, then by normalised
title+year" (§16.1) a query rather than a re-parse of every existing item on every import.

**Writer's `documents.content` is a structured JSON model of Eulen's own design**, because
§16.2 requires "never HTML and never a rendered blob" but does not fix the shape beyond
that. `eulen/workspace/writer_content.py` is where the shape is defined and validated;
this module only stores whatever it produces. `document_revisions` is append-only per
§32.54 — a revert writes a new revision rather than deleting the ones after the point it
reverts to, so "every assistant-authored change is attributable and reversible" holds
without an edit ever erasing what came before it.

**`document_citations` is `message_citations`, moved to a revision** (§10.12, §16.2). A
document's content changes across revisions, so a citation is anchored to the revision
that introduced it rather than to the document as a whole — the same reason
`corpus_chunks.search_vector` is written once per chunk rather than once per document.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from eulen.accounts.models import COURSE_LINKED
from eulen.data.base import Base, UnknownEnumValue, UserScopedMixin, native_enum, read_tolerant_enum

# --------------------------------------------------------------------------- Library ---


class LibraryItemKind(StrEnum):
    """How one `library_items` row came to exist (§16.1).

    Distinct from `corpus_documents.kind`, which says what the *document* is for
    retrieval purposes. This says what the *Library entry* is for the student's own
    organisation, and it is what a client branches on to render the right affordance —
    an upload shows ingestion progress, a bookmark shows nothing to ingest at all.
    """

    UPLOAD = "upload"
    """A personal file, ingested exactly like a chat attachment (§7.6, §7.7)."""

    PINNED_PASSAGE = "pinned_passage"
    """One quoted citation, saved out of a chat answer as a new personal document."""

    REFERENCE_IMPORT = "reference_import"
    """One entry synced or imported from Zotero, Mendeley or EndNote (§32.53)."""

    BOOKMARK = "bookmark"
    """A pointer at an existing corpus document this student did not create and does
    not own — never a copy of it."""


class LibraryIngestStatus(StrEnum):
    """Where one upload is in its own ingestion (§7.7), for `library_items` of kind
    `upload`.

    The same four states `chat/attachments.py`'s `IngestStatus` carries, for the same
    reason: an upload is usable in a turn only once `ready`, and `failed` carries a
    reason rather than collapsing into a single "done" that cannot tell a parsed
    document from one that never will be. Declared separately rather than imported,
    because `workspace` does not depend on `chat` — both depend on `knowledge`, and
    `Attachment.ingest_status` is a fact about the `attachments` table specifically.
    """

    PENDING = "pending"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class ReferenceManagerVendor(StrEnum):
    """§32.53's three reference-manager mechanisms."""

    ZOTERO = "zotero"
    MENDELEY = "mendeley"
    ENDNOTE = "endnote"


class LibraryItem(Base, UserScopedMixin):
    """§4.2's `library_items`: one entry in a student's flat, searchable, taggable
    Library (§16.1).

    **Flat by construction.** There is no parent-item or folder column: organisation is
    `tags` and full-text search over `title`, never a tree, which is what "search-first,
    not a folder tree" (§16.1) means at the schema level rather than only in a client.
    """

    __tablename__ = "library_items"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_library_items_user_id_users"),
        ForeignKeyConstraint(
            ["bookmarked_document_id"],
            ["corpus_documents.id"],
            name="fk_library_items_bookmarked_document_id_corpus_documents",
        ),
        ForeignKeyConstraint(
            ["source_record_id"],
            ["reference_import_records.id"],
            name="fk_library_items_source_record_id_reference_import_records",
        ),
        UniqueConstraint("source_record_id", name="uq_library_items_source_record_id"),
        Index("ix_library_items_user_id_created_at", "user_id", "created_at"),
        Index("ix_library_items_tags", "tags", postgresql_using="gin"),
        # **One Library entry per student per file, enforced by the database** (§16.1, §32.22).
        # This is the invariant the upload path reads for, so it is also the index that serves
        # that read. Partial, because only an upload has a digest — a bookmark, a pinned passage
        # and an imported entry have none, and "the same bytes twice" is a statement about
        # uploads alone.
        #
        # A constraint rather than a lookup because a lookup is a read followed by a write: two
        # simultaneous uploads of one file both read "no" and both insert, which is two
        # ingestions, two OCR bills and two embedding runs for bytes the student already has.
        # `data/locks.py` serialises the race so the loser takes the ordinary path; this is what
        # makes the duplicate impossible for a writer that never takes that lock.
        Index(
            "uq_library_items_user_upload_sha256",
            "user_id",
            "sha256",
            unique=True,
            postgresql_where=sql_text("sha256 IS NOT NULL"),
        ),
        # Soft deletion's small side, on `corpus_documents.deleted_at`'s reasoning.
        Index(
            "ix_library_items_deleted_at",
            "deleted_at",
            postgresql_where=sql_text("deleted_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    """Equal to `corpus_documents.id` for every kind except `bookmark` — see this
    module's docstring. No `ForeignKeyConstraint` enforces that equality, for the reason
    `Attachment.id` carries none: the row is created before ingestion has necessarily
    written the corpus document it names, and a constraint against a not-yet-existing
    row would make every insert order-dependent."""

    kind: Mapped[LibraryItemKind] = mapped_column(
        native_enum(LibraryItemKind, "library_item_kind"), nullable=False
    )

    title: Mapped[str] = mapped_column(nullable=False)
    """What the Library list shows. Denormalised from the corpus document's own title
    (or set directly for a bookmark) so a flat, searchable list reads this table alone —
    the same reasoning `Attachment.filename` is stored rather than looked up."""

    tags: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'"), nullable=False
    )
    note: Mapped[str | None] = mapped_column(default=None)
    """A student's own annotation on why they saved this. Never model-visible."""

    course_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), server_default=sql_text("'{}'"), nullable=False
    )
    """The catalogue courses this is filed under (`accounts.models.Course`), each once, in the
    order the student added them; empty for none (§32.135). A course page lists the item where its
    course is among them. An array, as `tags` is, rather than a join table: it is only ever read
    with its item, and a course is never deleted, only withdrawn, so no entry can come to name
    nothing. Changed one course at a time (`library.add_course`, `library.take_out_of_course`)."""

    source_document_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    source_chunk_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """Where a `pinned_passage` was copied from — the original document and chunk, kept
    for provenance. Not a foreign key: the source may be a shared, unowned document
    (a book, a cached page) this row must not gain write access to."""

    bookmarked_document_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The document a `bookmark` points at. Non-null exactly for that kind."""

    source_record_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The bibliographic record backing a `reference_import`. Unique where set, because
    one imported record is one Library entry (§16.1's dedup)."""

    deleted_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the student removed this item from their Library, or null while it is there (§16.1).

    **Removal is not destruction** (`corpus_documents.deleted_at` carries the argument in full).
    What this column is, specifically, is the *visibility* bit: a non-null value keeps the item
    out of `list_items`, out of `get_item`, and — through `corpus_documents.deleted_at` — out of
    retrieval and out of anything a new citation may point at. Nothing is dropped, so a re-upload
    of the identical bytes restores this row and its ids rather than replacing them.

    **Paired with the document's own column rather than a join.** A bookmark owns no document
    and is still an item a student may remove, so the item needs the bit regardless; and the
    corpus layer must never read `library_items` to decide what retrieval may return (§1's
    dependency direction), so the document carries its own copy of the same fact.
    """

    # ------------------------------------------------------------- upload ingestion ---
    # Mirrors `chat/attachments.py`'s `Attachment` columns, for the `upload` kind only.
    # Null for every other kind, which is the honest shape: a bookmark has nothing to
    # ingest and a pinned passage or reference import is written synchronously.

    mime: Mapped[str | None] = mapped_column(default=None)
    bytes: Mapped[int | None] = mapped_column(Integer, default=None)
    sha256: Mapped[str | None] = mapped_column(default=None)
    storage_key: Mapped[str | None] = mapped_column(default=None)
    ingest_status: Mapped[LibraryIngestStatus | None] = mapped_column(
        native_enum(LibraryIngestStatus, "library_ingest_status"), default=None
    )
    ingest_engine: Mapped[str | None] = mapped_column(default=None)
    """Which engine read it, or, until one has, the reservation it is read for
    (`Attachment.ingest_engine`)."""

    page_count: Mapped[int | None] = mapped_column(Integer, default=None)
    error_reason: Mapped[str | None] = mapped_column(default=None)
    ingested_at: Mapped[datetime | None] = mapped_column(default=None)

    ingest_status_changed_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )
    """When `ingest_status` last changed.

    What the stalled-ingestion sweeper reads (`knowledge/jobs.py`): a row that has
    sat `pending` or `processing` for longer than any job can legitimately run is a row whose
    worker died, whose job was lost or whose time limit expired, and it needs a terminal state
    rather than a spinner. Written wherever the status is, by the ingestion store."""


class ReadingPosition(Base, UserScopedMixin):
    """`reading_positions`: the page a student was last on in one of their own files (§16.1).

    **The student's place, kept where every device can read it.** A student who closes a
    chapter on a laptop and opens it on a phone should land on the page they left, which a
    position held in one browser cannot give them. One row per student per file, written by
    `PUT /v1/library/items/{id}/position` or `PUT /v1/attachments/{id}/position` and read by
    their `GET` (`eulen/workspace/reading.py`).

    **Keyed on the file's corpus document**, which is the Library upload's id or the
    attachment's id alike (this module's docstring; `Attachment.id`), so one table serves both
    doors and a key cannot name a file that has no text behind it.

    **Last read wins, by the time the student was on the page** (`read_at`), not by the order
    writes arrive: a device that was offline and syncs late must not take a student back to
    where they were an hour ago. `updated_at` is when the row was last written, for an
    operator.

    **The primary key is `(document_id, user_id)`** — the same key as `(user_id, document_id)` —
    ordered so that §4.2's own index on `user_id` (`UserScopedMixin`) is not a second copy of
    the primary key's on a table a reader writes to every few seconds.
    """

    __tablename__ = "reading_positions"
    __table_args__ = (
        PrimaryKeyConstraint("document_id", "user_id", name="pk_reading_positions"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_reading_positions_user_id_users"),
        ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_reading_positions_document_id_corpus_documents",
        ),
        CheckConstraint("page >= 1", name="page_is_positive"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The file's corpus document — its Library item's or its attachment's own id."""

    page: Mapped[int] = mapped_column(Integer, nullable=False)
    """The 1-based page the student was on."""

    read_at: Mapped[datetime] = mapped_column(nullable=False)
    """When the student was on `page`, as their device reported it — never later than the
    moment it was stored, give or take `reading.CLOCK_SKEW`."""

    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)
    """When this row was last written."""


class PageRead(Base, UserScopedMixin):
    """`page_reads`: each page a student has read in one of their own files, and when they last did
    (§16.1, §32.142).

    `reading_positions` holds the one page to come back to; this holds all of them, because whether
    a day was studied by reading is a question about how many (§17.2). Written beside the position
    (`reading.record`), keyed and scoped as it is, and gone with the file as it is."""

    __tablename__ = "page_reads"
    __table_args__ = (
        PrimaryKeyConstraint("document_id", "user_id", "page", name="pk_page_reads"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_page_reads_user_id_users"),
        ForeignKeyConstraint(
            ["document_id"],
            ["corpus_documents.id"],
            name="fk_page_reads_document_id_corpus_documents",
        ),
        CheckConstraint("page >= 1", name="page_is_positive"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The file's corpus document, as `ReadingPosition.document_id` is."""

    page: Mapped[int] = mapped_column(Integer, nullable=False)
    """The 1-based page read."""

    read_at: Mapped[datetime] = mapped_column(nullable=False)
    """When the student was last on it, by the server's clock."""


class ReferenceImportRecord(Base, UserScopedMixin):
    """§4.2's `reference_import_records`: one bibliographic record imported from a reference
    manager (§16.1, §32.53), and the input to BibTeX/RIS export (§16.4).

    `user_id` denormalised from `library_items.owner_user_id` rather than reached by
    join, because "deduplicated by DOI, then by normalised title+year" (§16.1) is a
    per-student check that runs on every imported entry — the busiest read this table
    has, and the one §32.21 wants filtered in application code without a join to get
    there.
    """

    __tablename__ = "reference_import_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_reference_import_records_user_id_users"
        ),
        Index("ix_reference_import_records_user_id_doi", "user_id", "doi"),
        Index(
            "ix_reference_import_records_user_id_normalised_title_year",
            "user_id",
            "normalised_title",
            "year",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    vendor: Mapped[ReferenceManagerVendor | None] = mapped_column(
        native_enum(ReferenceManagerVendor, "reference_manager_vendor"), default=None
    )
    """Which reference manager it came from; null for one the student added themselves."""
    vendor_item_id: Mapped[str | None] = mapped_column(default=None)
    """The vendor's own identifier for this record, for diagnostics and re-sync. Not
    Eulen's dedup key — §16.1 specifies DOI then normalised title+year, not a vendor id,
    because the same paper synced from two vendors must still dedupe to one entry.

    One narrow exception: where neither finds a Zotero or Mendeley item, because it has no title
    and no DOI or the student has corrected them since, its id, which is unique per item in the
    student's library, is how a second sync knows it already holds it
    (`reference_manager.service._known`)."""

    doi: Mapped[str | None] = mapped_column(default=None)
    normalised_title: Mapped[str] = mapped_column(nullable=False)
    year: Mapped[int | None] = mapped_column(Integer, default=None)

    title: Mapped[str] = mapped_column(nullable=False)
    authors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB(none_as_null=True), server_default=sql_text("'[]'"), nullable=False
    )
    venue: Mapped[str | None] = mapped_column(default=None)
    url: Mapped[str | None] = mapped_column(default=None)
    abstract: Mapped[str | None] = mapped_column(default=None)
    """The record's abstract, where the vendor supplied one. Carried to BibTeX/RIS export and
    into the item's metadata chunk, so an imported paper is retrievable by what it is about
    (§16.1, §16.4)."""
    volume: Mapped[str | None] = mapped_column(default=None)
    issue: Mapped[str | None] = mapped_column(default=None)
    pages: Mapped[str | None] = mapped_column(default=None)
    """One page or a range written with a single hyphen (`entries.page_range`)."""
    publisher: Mapped[str | None] = mapped_column(default=None)
    """Who published it, where the source says so apart from `venue`."""
    place: Mapped[str | None] = mapped_column(default=None)
    """Where the publisher is."""
    edition: Mapped[str | None] = mapped_column(default=None)
    editors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB(none_as_null=True), server_default=sql_text("'[]'"), nullable=False
    )
    """In the shape `authors` has."""
    published_on: Mapped[str | None] = mapped_column(default=None)
    """The publication date as far as it is stated: `2024`, `2024-05` or `2024-05-17`. `year` stays
    the column dedup and search read."""
    accessed_on: Mapped[date | None] = mapped_column(default=None)
    """When the student opened it, which styles cite for a web page."""
    item_type: Mapped[str | None] = mapped_column(default=None)
    """The vendor's own item-type string (`journalArticle`, `book`, ...), kept as text
    rather than an enum for the reason `corpus_documents.parse_engine` is: three vendors
    each have their own taxonomy, and a native enum would need to anticipate all of
    them."""

    raw_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB(none_as_null=True), server_default=sql_text("'{}'"), nullable=False
    )
    """The imported record in full, as its source gave it. The normalised columns above are
    what dedup, search and BibTeX/RIS export read; export reads this only for a thesis's
    degree, which no column holds (`bibliography._thesis_degree`), and a file import's
    record that neither its DOI nor its title and year finds, because it has none or the student
    has corrected them, is recognised by it (`service._known`)."""


class ReferenceManagerConnection(Base, UserScopedMixin):
    """§4.2's `reference_manager_connections`: one student's OAuth grant to Zotero or
    Mendeley (§32.53). EndNote has no row here — it is file import, never a connection.
    """

    __tablename__ = "reference_manager_connections"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_reference_manager_connections_user_id_users"
        ),
        UniqueConstraint("user_id", "vendor", name="uq_reference_manager_connections_user_vendor"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    vendor: Mapped[ReferenceManagerVendor] = mapped_column(
        native_enum(ReferenceManagerVendor, "reference_manager_vendor"), nullable=False
    )
    access_token: Mapped[str] = mapped_column(nullable=False)
    """**Stored encrypted** (AES-256-GCM, `eulen/security/secretbox.py`), as are the two columns
    below, each bound to this row and column. Read and written only through
    `reference_manager/connections.py`, which is the one place that opens or seals them; nothing
    else may select these three columns and use the value."""

    access_token_secret: Mapped[str | None] = mapped_column(default=None)
    """Zotero's API key, which it returns as the token and its secret alike and every read
    presents (§32.53). It does not expire. Null for Mendeley, whose `access_token` carries a
    `refresh_token` instead. Stored encrypted."""

    refresh_token: Mapped[str | None] = mapped_column(default=None)
    """Mendeley's refresh token. Stored encrypted; replaced whenever Mendeley rotates it."""

    token_expires_at: Mapped[datetime | None] = mapped_column(default=None)
    """When `access_token` stops working: Mendeley's, an hour after it is issued. Null for
    Zotero's, which do not expire."""

    external_account_id: Mapped[str | None] = mapped_column(default=None)
    """The vendor's own account/library identifier — Zotero's `userID`, Mendeley's
    profile id — needed to know which library an import call reads."""

    status: Mapped[str] = mapped_column(server_default="connected", nullable=False)
    """`connected`, or `reauthorization_required` once the vendor has revoked or refused the
    grant and only the student can renew it (`connections.ConnectionStatus`)."""

    last_sync_at: Mapped[datetime | None] = mapped_column(default=None)
    last_sync_outcome: Mapped[str | None] = mapped_column(default=None)
    """How the last sync ended: `ok`, `truncated`, `rate_limited`, `unauthorized`,
    `provider_error`, `save_failed` or `tokens_unreadable` (`connections.SyncOutcome`). A typed
    code, for a client to write its own copy for (§26.3)."""

    last_sync_imported: Mapped[int | None] = mapped_column(Integer, default=None)
    last_sync_skipped: Mapped[int | None] = mapped_column(Integer, default=None)
    """What the last successful sync wrote and what it found already there."""


class ReferenceFileImportStatus(StrEnum):
    """Where one EndNote file import stands (§16.1)."""

    PENDING = "pending"
    """Opened, and its job has not finished: the file may not have been uploaded yet."""

    IMPORTED = "imported"
    """Read to its end; `imported` and `skipped` say what it wrote and what was already there."""

    FAILED = "failed"
    """Ended without importing, for the `reason` recorded."""


class ReferenceFileImportReason(StrEnum):
    """Why a file import failed, as a stable code a client words itself (§26.3)."""

    UNRECOGNISED_FILE = "unrecognised_file"
    """Not a `.ris`, `.bib` or EndNote `.xml` export this backend can read."""

    DIGEST_MISMATCH = "digest_mismatch"
    """The bytes that arrived are not the file the import was opened for."""

    UPLOAD_NOT_RECEIVED = "upload_not_received"
    """The file never arrived."""

    IMPORT_FAILED = "import_failed"
    """The import itself failed on every attempt it was given; the file was readable."""


class ReferenceFileImport(Base, UserScopedMixin):
    """One EndNote file import and how it ended (§16.1).

    A file import runs on a worker after the client has uploaded the file, so without a row its
    outcome reached nobody: the job's return value is read by no one, and a student who uploaded
    the wrong file was shown nothing at all. `POST /v1/reference-managers/endnote/import` writes
    this row `pending`; the job writes the terminal state, and `GET
    /v1/reference-managers/endnote/imports/{id}` reads it. Zotero and Mendeley need none: their
    sync outcome lives on the connection (`ReferenceManagerConnection.last_sync_outcome`)."""

    __tablename__ = "reference_file_imports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_reference_file_imports_user_id_users"
        ),
        Index("ix_reference_file_imports_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    filename: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[ReferenceFileImportStatus] = mapped_column(
        native_enum(ReferenceFileImportStatus, "reference_file_import_status"), nullable=False
    )
    reason: Mapped[str | None] = mapped_column(default=None)
    """A `ReferenceFileImportReason` where `failed`; null otherwise. Text rather than a native
    enum, as every other failure reason in this schema is, so a reason can be added without an
    `ALTER TYPE`."""
    imported: Mapped[int | None] = mapped_column(Integer, default=None)
    skipped: Mapped[int | None] = mapped_column(Integer, default=None)
    """What an `imported` file wrote, and what it found already in the Library; null until then."""
    finished_at: Mapped[datetime | None] = mapped_column(default=None)


# ---------------------------------------------------------------------------- Writer ---


class EditorKind(StrEnum):
    """§16.2's three sub-editors sharing one shell."""

    DOC = "doc"
    SHEET = "sheet"
    SLIDES = "slides"


class RevisionOrigin(StrEnum):
    """Who authored one revision (§16.2, §32.54).

    Two members, not more: Eulen drafts *with* the student, and every change either the
    student made directly or an assistant suggestion produced is one or the other. A
    revert is recorded as `user`, because accepting or rejecting a prior state is the
    student's own act even though the content it restores may be one Eulen wrote.
    """

    USER = "user"
    ASSISTANT = "assistant"


class Document(Base, UserScopedMixin):
    """§4.2's `documents`, exactly as §16.2's pseudo-schema names it."""

    __tablename__ = "documents"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_documents_user_id_users"),
        ForeignKeyConstraint(["course_id"], ["courses.id"], name="fk_documents_course_id_courses"),
        Index("ix_documents_user_id_updated_at", "user_id", "updated_at"),
        # A course page's listing of one student's documents (`course_id`).
        Index(
            "ix_documents_user_id_course_id",
            "user_id",
            "course_id",
            postgresql_where=sql_text(COURSE_LINKED),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    kind: Mapped[EditorKind] = mapped_column(native_enum(EditorKind, "editor_kind"), nullable=False)
    title: Mapped[str] = mapped_column(nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True), nullable=False)
    """The current, structured content — never HTML, never a rendered blob (§16.2,
    §32.54). Its shape is `eulen/workspace/writer_content.py`'s, keyed by `kind`."""

    course_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The catalogue course the document is for, or null. One, where a file may be in several: a
    document is written for one of them."""

    version: Mapped[int] = mapped_column(
        Integer, default=1, server_default=sql_text("1"), nullable=False
    )
    """The document's revision counter, incremented on every write that changes content
    (§16.2). A client sends the version it loaded as `If-Match`; a save against a version
    another device has moved past is refused (`409`) rather than silently overwriting it."""

    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )
    deleted_at: Mapped[datetime | None] = mapped_column(default=None)
    """§4.6's soft delete. A deleted document is hidden from its own student and excluded
    from every list, exactly as a deleted account is (§4.6)."""


class DocumentRevision(Base):
    """§4.2's `document_revisions`: append-only, one full content snapshot per entry
    (§16.2, §32.54).

    Not user-scoped: every row is read through its document, whose ownership is checked
    once — the same asymmetry `messages` and `generations` already carry (§4.2).
    """

    __tablename__ = "document_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id"], ["documents.id"], name="fk_document_revisions_document_id_documents"
        ),
        Index("ix_document_revisions_document_id_created_at", "document_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    """The document's `version` at the moment of this write — a total order for the history
    (§16.2). `created_at` alone cannot order it: two revisions written in one transaction
    share that transaction's instant exactly, which leaves "the one before this" to chance."""
    origin: Mapped[RevisionOrigin] = mapped_column(
        native_enum(RevisionOrigin, "revision_origin"), nullable=False
    )
    generation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The assistant turn that produced this revision, or null for a user edit. Not a
    foreign key, for the reason `deep_research_runs.message_id` is not one: this row
    must remain queryable regardless of what retention later does to `generations`."""

    restored_from_revision_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """For a revert, the revision whose content it restored; null for every other write
    (migration 0081). What lets a history say "restored the version of 14:02" rather than show
    a revert as an unexplained change. Not a foreign key, for `generation_id`'s reason: the
    record of what a revert restored is history, and history here outlives nothing."""


class DocumentCitation(Base):
    """§4.2's `document_citations`: `message_citations`, anchored to a revision instead
    of a message (§10.12, §16.2).

    A document's content changes across revisions, so a citation belongs to the revision
    that introduced it — the same verification `eulen/knowledge/citations.py` already
    runs for Chat, applied here to an inline citation in Writer content rather than a
    chat answer.
    """

    __tablename__ = "document_citations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["document_id"], ["documents.id"], name="fk_document_citations_document_id_documents"
        ),
        ForeignKeyConstraint(
            ["revision_id"],
            ["document_revisions.id"],
            name="fk_document_citations_revision_id_document_revisions",
        ),
        ForeignKeyConstraint(
            ["chunk_id"],
            ["corpus_chunks.id"],
            name="fk_document_citations_chunk_id_corpus_chunks",
            ondelete="SET NULL",
        ),
        Index("ix_document_citations_revision_id", "revision_id"),
        # As `message_citations`: deleting a passage looks here for what cites it.
        Index("ix_document_citations_chunk_id", "chunk_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    chunk_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """References `corpus_chunks` by name rather than by import, exactly as
    `message_citations.chunk_id` does — the direction of the dependency stays the one §1
    draws. `ON DELETE SET NULL` (migration 0029), so when a source is erased
    (`knowledge/lifecycle.purge`) this row keeps the quoted words with only its pointer
    cleared, where an answer's citation goes with its source. Also null for a citation whose
    verification never resolved a chunk."""

    source_chunk_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The chunk the citation named **as written**, which outlives the pointer above
    (migration 0032). An erased source nulls `chunk_id` through the foreign key; this keeps the
    identity the snapshot belongs to, so the export can tell "the source is gone" from "there
    never was one"."""
    source_document_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The corpus document the passage came from, as written — the snapshot's provenance."""
    source_title: Mapped[str | None] = mapped_column(default=None)
    """The source's title at the moment the citation was verified (§16.2). It is what a
    bibliography line names once the source itself is gone, so a removed source is *marked*
    rather than silently rendered as a bare quotation."""

    quote: Mapped[str] = mapped_column(nullable=False)
    page: Mapped[int | None] = mapped_column(Integer, default=None)
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False)


class EditRequestStatus(StrEnum):
    """Where one assistant edit stands (§16.2, §32.54)."""

    PENDING = "pending"
    """Accepted, and the assistant is answering. A row in this state exists so a retry of the
    same request cannot buy a second model call."""
    APPLIED = "applied"
    """The revision was written. `revision_id` names it."""
    REFUSED = "refused"
    """The assistant's answer could not be used, and nothing was written. `error_reason` says
    why, and it is the same reason a retry returns."""
    PROPOSED = "proposed"
    """The assistant answered and the answer passed every gate a write would, but the document
    is unchanged: `proposed_content` waits for the student to accept or discard it (§16.2's
    "drafts with the student", migration 0081)."""
    DISCARDED = "discarded"
    """The student declined a proposal. Nothing was written, and the row stays as the record
    that it was asked for and answered."""


class DocumentEditRequest(Base, UserScopedMixin):
    """One ask the assistant answered into a document (§16.2, §32.54).

    **What makes an assistant-authored revision attributable.** `document_revisions.origin`
    says *that* the assistant wrote a change; this says *what was asked for*, in the student's
    own words, and which revision carried it out. §16.2's "suggestions and edits appear in the
    document, attributable and reversible" needs the first half to be legible somewhere other
    than the revision's content, which is the result and not the request.

    **And what makes the request idempotent, which is a billing property.** Answering one costs
    a model call, so a client that retries after a dropped connection must not be charged
    twice; `(user_id, idempotency_key)` is unique, and a retry finds this row instead of making
    a second call. The key is the client's, so it is null for a request that carried none —
    and every such request is its own edit, which is what the student asked for.

    **A refused request is a row, not an absence.** The refusal is what a retry must be told,
    and it is also the record that the student asked and got nothing.
    """

    __tablename__ = "document_edit_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_document_edit_requests_user_id_users"
        ),
        ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name="fk_document_edit_requests_document_id_documents",
        ),
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_document_edit_requests_user_id_idempotency_key"
        ),
        Index("ix_document_edit_requests_document_id_created_at", "document_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    instruction: Mapped[str] = mapped_column(nullable=False)
    """What the student asked for, as they wrote it."""

    target: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    """Which part of the document the edit was scoped to, or null for a whole-document draft
    (`writer_content.EditTarget`). Stored as the request carried it, so the record says what was
    asked rather than what a later version of the target schema means."""

    status: Mapped[EditRequestStatus] = mapped_column(
        native_enum(EditRequestStatus, "edit_request_status"), nullable=False
    )
    revision_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The revision this request produced. **Not a foreign key**, for the same reason
    `document_revisions.generation_id` is not: history here outlives nothing, but a cascade
    from a revision back onto the request that caused it would make the request's own record
    disappear with an edit the student may revert."""

    error_reason: Mapped[str | None] = mapped_column(default=None)
    idempotency_key: Mapped[str | None] = mapped_column(default=None)

    skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'"), nullable=False
    )
    """The skills the student asked this draft to follow, by identifier (§15.6) — part of what
    was asked, beside the instruction."""

    applied_skills: Mapped[list[str] | None] = mapped_column(ARRAY(Text), default=None)
    """The skills the draft followed — the student's, then any Eulen picked for a category left
    free — once it was answered; null until then (§15.6). What makes a revision written in a
    citation style attributable to the choice that asked for it."""

    proposed_content: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), default=None
    )
    """For a proposal, the whole content the document would hold once it is accepted, in the
    canonical stored form (`writer_content.serialise`); null for a draft written straight into
    the document (migration 0081). Whole rather than a region, so accepting it is one write of
    known content and a review can diff it against the version it was made from."""

    base_version: Mapped[int | None] = mapped_column(Integer, default=None)
    """For a proposal, the document's `version` the proposal was made against; null for a draft
    written straight into the document. What marks the row as a proposal, and what an accept is
    checked against: a document that has moved on is not the one Eulen proposed a change to."""

    @property
    def is_proposal(self) -> bool:
        """Whether this request asked for a proposal rather than a written draft."""
        return self.base_version is not None


class DocumentFeedback(Base, UserScopedMixin):
    """Eulen's reading of a document against a set of criteria (§16.2).

    **It names the version it read and nothing else of the document's.** Feedback writes no
    revision and proposes no change, so a document is exactly what it was before it was asked for.
    What it says stays true of that version, which the history keeps.

    Written before the model is asked, as `DocumentEditRequest` is and for the same reason: a
    retry under its key finds it rather than paying for a second reading.
    """

    __tablename__ = "document_feedback"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_document_feedback_user_id_users"),
        ForeignKeyConstraint(
            ["document_id"], ["documents.id"], name="fk_document_feedback_document_id_documents"
        ),
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_document_feedback_user_id_idempotency_key"
        ),
        Index("ix_document_feedback_document_id_created_at", "document_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    """The document's `version` when it was read."""
    revision_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The revision that holds that version. Not a foreign key, as no reference to a revision
    here is."""
    instructions: Mapped[str | None] = mapped_column(default=None)
    """The assignment's instructions or rubric as the student gave them, or null."""
    rubric_item_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The Library item the rubric was read from, or null. Not a foreign key: the item may be
    erased, and the feedback it shaped stays."""
    rubric_title: Mapped[str | None] = mapped_column(default=None)
    """That item's title when it was read."""
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    """What was said, as `feedback.Feedback` writes it; null while it is being written."""
    compared_with_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The earlier feedback on this document this one is compared with, or null."""
    idempotency_key: Mapped[str | None] = mapped_column(default=None)


# --------------------------------------------------------------- Flashcards & quizzes ---


class CardSetKind(StrEnum):
    FLASHCARDS = "flashcards"
    QUIZ = "quiz"
    TERMS = "terms"
    """Key terms: flashcards whose prompt is a term and whose answer is its definition, so one set
    is both a glossary to look things up in and a deck to study."""


class CardSetCreator(StrEnum):
    """Who produced a card set (§16.3): the student writing it, Eulen generating it from their
    material, or an agent task's run.

    `generated` was `skill` until the skills redesign of 2026-11-12 (§32.112): generation is a
    platform capability, not one of Eulen's skills, and once a set could also *follow* skills
    (`CardSet.skills`) the old name said something about the set that was not true."""

    USER = "user"
    GENERATED = "generated"
    AGENT_TASK = "agent_task"


class CardKind(StrEnum):
    """One card's shape, per §16.3's "typed shape per card kind"."""

    FLASHCARD = "flashcard"
    MULTIPLE_CHOICE = "multiple_choice"
    SHORT_ANSWER = "short_answer"


class CardSetSourceKind(StrEnum):
    """What a generated set was made from (§16.3): a Writer document, a Library item, one answer in
    a conversation, or a whole conversation, for what the student could not answer in it."""

    DOCUMENT = "document"
    LIBRARY_ITEM = "library_item"
    MESSAGE = "message"
    THREAD = "thread"


class CardSet(Base, UserScopedMixin):
    """§4.2's `card_sets`: one set of flashcards or quiz questions (§16.3)."""

    __tablename__ = "card_sets"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_card_sets_user_id_users"),
        ForeignKeyConstraint(["course_id"], ["courses.id"], name="fk_card_sets_course_id_courses"),
        # A course page's listing of one student's card sets (`course_id`).
        Index(
            "ix_card_sets_user_id_course_id",
            "user_id",
            "course_id",
            postgresql_where=sql_text(COURSE_LINKED),
        ),
        Index("ix_card_sets_user_id_created_at", "user_id", "created_at"),
        # Governing the idempotency key, and Postgres ignores nulls in a unique constraint, so
        # a set a student made by hand (no key) does not collide with another.
        UniqueConstraint("user_id", "idempotency_key", name="uq_card_sets_user_id_idempotency_key"),
        # A source is a kind and an id together, and only an answer names its thread.
        CheckConstraint(
            "(source_kind IS NULL) = (source_id IS NULL)"
            " AND (source_thread_id IS NULL OR source_kind = 'message')",
            name="source_reference",
        ),
        CheckConstraint(
            "(source_first_page IS NULL) = (source_last_page IS NULL)"
            " AND (source_first_page IS NULL"
            " OR (source_first_page >= 1 AND source_last_page >= source_first_page))",
            name="source_pages",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(nullable=False)
    course_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The catalogue course this belongs to (`accounts.models.Course`), or null. Set by the
    student, from a course's page or a picker; it changes what a course page lists and, for a
    conversation, what its turns are about. Never anyone else's to read."""
    kind: Mapped[CardSetKind] = mapped_column(
        native_enum(CardSetKind, "card_set_kind"), nullable=False
    )
    created_by: Mapped[CardSetCreator] = mapped_column(
        native_enum(CardSetCreator, "card_set_creator"), nullable=False
    )
    source_task_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """Which agent task produced this set, or null for one the student wrote or generated
    directly. Not a foreign key, for the same cross-package reason `deep_research_runs.
    message_id` is not one — `workspace` does not depend on `agent`."""

    skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=sql_text("'{}'"), nullable=False
    )
    """The skills a generated set followed, by identifier (§15.6): the student's, then any Eulen
    picked. Empty for a set the student wrote and for one generated without a skill."""

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    """What makes generating this set once mean once (§16.3, §24.3).

    **Generation costs a model call, so a retry must not buy a second one.** The route takes
    the key from the client's `Idempotency-Key`; an agent task derives one from the run it
    belongs to, which is what stops a redelivered run producing the same set twice. Unique
    per student, so one student's key can never collide with another's. A set the student typed
    carries one too when the client sent `Idempotency-Key`, so a retried create returns the set
    the first request wrote rather than making a second."""

    source_kind: Mapped[CardSetSourceKind | None] = mapped_column(
        native_enum(CardSetSourceKind, "card_set_source_kind"), default=None
    )
    """What a generated set was made from, or null for a set the student wrote or an agent task
    produced. What lets an item's page list the sets made from it."""

    source_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The document, Library item, message or thread the set was made from. Not a foreign key: they
    live in different tables, and a source the student later removes must not take their set with
    it — the set is theirs whatever happened to its material."""

    source_thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The thread of a message source, so a client can link back to the answer without a second
    read. Null for every other source."""

    source_first_page: Mapped[int | None] = mapped_column(Integer, default=None)
    source_last_page: Mapped[int | None] = mapped_column(Integer, default=None)
    """The pages of the source the student chose to make the set from, both ends included, or null
    where it was made from all of it."""


class Card(Base):
    """§4.2's `cards`: one flashcard or quiz question, typed by `kind` (§16.3).

    Not user-scoped: read through its set, whose ownership is checked once.
    """

    __tablename__ = "cards"
    __table_args__ = (
        ForeignKeyConstraint(
            ["card_set_id"], ["card_sets.id"], name="fk_cards_card_set_id_card_sets"
        ),
        Index("ix_cards_card_set_id_order_index", "card_set_id", "order_index"),
        # Where a card came from is known only through the words that were found there.
        CheckConstraint(
            "source_quote IS NOT NULL OR (source_page IS NULL AND source_title IS NULL"
            " AND source_document_id IS NULL)",
            name="source_reference",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    card_set_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    order_index: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[CardKind] = mapped_column(native_enum(CardKind, "card_kind"), nullable=False)
    prompt: Mapped[str] = mapped_column(nullable=False)
    answer: Mapped[str] = mapped_column(nullable=False)
    choices: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    """Multiple-choice options, in order. Non-null exactly when `kind` is
    `multiple_choice`."""

    explanation: Mapped[str | None] = mapped_column(default=None)
    """Why the answer is right, or null for a card that says nothing beyond its answer."""

    source_quote: Mapped[str | None] = mapped_column(default=None)
    """The words of the material the card rests on, as the material holds them. Set only where they
    were found there (`card_material.Material.evidence`), and null otherwise."""

    source_page: Mapped[int | None] = mapped_column(Integer, default=None)
    """The page those words are on, or null where the material has no pages."""

    source_title: Mapped[str | None] = mapped_column(default=None)
    """What the words are from, as it was titled then: it still reads once the source is gone."""

    source_document_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The corpus document the words are in. Not a foreign key, for `CardSet.source_id`'s reason:
    whether the student can open it is asked when the card is read (`library.openable_files`)."""


class CardAttemptScope(StrEnum):
    """Which of a set's cards one attempt covered (§16.3)."""

    SET = "set"
    """Every card in the set."""

    RETAKE = "retake"
    """Exactly one prior attempt's missed cards (`retake_of_attempt_id`)."""

    CARDS = "cards"
    """The cards the student chose to answer: a due review, or the answered part of a session
    left early."""


class CardSetAttempt(Base, UserScopedMixin):
    """One pass through a card set — what a student got right, and when (§16.3).

    **The review surface's own record, and the reason it is two tables rather than a JSONB
    blob.** A quiz result is per card: which ones were right is the whole of it, and a
    document of answers would make "how am I doing on this set" a parse rather than a query.
    `score` and `total` are denormalised beside the rows because the history surface reads
    them and nothing else, and recomputing a score from its own rows to list ten of them is
    ten aggregates for one screen.

    **User-scoped, unlike `cards`.** A card belongs to a set and is read through it; an attempt
    is the student's own act and is read directly by the student it belongs to."""

    __tablename__ = "card_set_attempts"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_card_set_attempts_user_id_users"),
        ForeignKeyConstraint(
            ["card_set_id"],
            ["card_sets.id"],
            name="fk_card_set_attempts_card_set_id_card_sets",
        ),
        # The history surface: one student's attempts at one set, newest first.
        Index(
            "ix_card_set_attempts_user_id_card_set_id_created_at",
            "user_id",
            "card_set_id",
            "created_at",
        ),
        # A retried review is the attempt the first request stored, never a second one. Per set,
        # because one saved cross-set review writes one attempt per set under a single key.
        UniqueConstraint(
            "user_id",
            "idempotency_key",
            "card_set_id",
            name="uq_card_set_attempts_user_id_idempotency_key_card_set_id",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    card_set_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    scope: Mapped[CardAttemptScope | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(CardAttemptScope, "card_attempt_scope"),
        server_default=CardAttemptScope.SET.value,
        nullable=False,
    )
    """Which cards the attempt covered, so a history line's `total` reads on its own: the set's
    size, one attempt's misses, or the cards the student chose."""

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    """The client's `Idempotency-Key`, where it sent one. A repeat under the same key returns
    this attempt and schedules nothing again: a review counted twice would move every card's
    next review as if the student had answered it twice."""

    score: Mapped[int] = mapped_column(Integer, nullable=False)
    """How many cards were answered correctly."""
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    """How many cards this attempt covered. Recorded rather than counted later, because a
    set can grow: an old attempt's score out of a *new* total would be a different fact from
    the one the student was shown.

    It is the set's size for a pass through the whole set, and the size of the missed scope
    for a retake (`retake_of_attempt_id`) — which is why the count is recorded here and the
    cards it covered are recorded as rows, rather than either being re-derived later."""
    retake_of_attempt_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The attempt this pass was a retake of, or null for a pass through the whole set.

    **The scope is that attempt's stored incorrect cards**, so `score` is out of a `total`
    that is the scope's size rather than the set's. Historical verdicts stay immutable: a
    retake adds a row and never edits the one it names.

    **Deliberately not a foreign key**, for the reason `document_edit_requests.revision_id`
    carries none: the only deletion path takes a set's attempts together, and a cascade from
    the attempt named here would take the retake with it — a rule this record does not want.
    The link is validated at write (`cards.record_attempt`)."""


class CardAttempt(Base):
    """One card's result within an attempt (§16.3).

    Not user-scoped: read through its attempt, whose ownership is checked once — the same
    asymmetry `cards` has with its set.

    **`answer` is the student's own text and nothing checks it against the card's stored
    answer at read time.** The verdict is computed once, when the attempt is made, and stored
    as `correct`; a card the student later edits must not retroactively change what they
    scored on an attempt that has already happened.
    """

    __tablename__ = "card_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["attempt_id"],
            ["card_set_attempts.id"],
            name="fk_card_attempts_attempt_id_card_set_attempts",
        ),
        ForeignKeyConstraint(["card_id"], ["cards.id"], name="fk_card_attempts_card_id_cards"),
        UniqueConstraint("attempt_id", "card_id", name="uq_card_attempts_attempt_id_card_id"),
        # What each card was last answered with (`cards.missed_cards`), and taking one card out.
        Index("ix_card_attempts_card_id", "card_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    attempt_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    card_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    answer: Mapped[str | None] = mapped_column(default=None)
    """What the student answered, or null where the card is a flashcard and the verdict is
    their own self-report rather than a string to compare. A flashcard saved from a conversation
    has one here, from its first answer: what they wrote there (`cards.save_missed`)."""
    correct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    confident: Mapped[bool | None] = mapped_column(Boolean, default=None)
    """`false` where the student marked a right answer as a guess, which schedules the card
    sooner; null where they said nothing."""

    self_graded: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("false"), nullable=False
    )
    """Whether `correct` is the student's own verdict on a short-answer card rather than Eulen's
    comparison — "I had it right" over a near miss the exact match could not accept."""


class CardScheduleState(StrEnum):
    """Where a scheduled card stands in FSRS (§16.3). A card with no schedule is new."""

    LEARNING = "learning"
    REVIEW = "review"
    RELEARNING = "relearning"


class CardSchedule(Base, UserScopedMixin):
    """When one card is next due, and the FSRS memory state that decided it (§16.3).

    **One row per card, written by the review that last saw it**, in that attempt's transaction
    (`card_scheduling.review`), so a schedule never runs ahead of or behind the attempts that
    produced it. A card without a row has never been reviewed since scheduling began — "new".

    `user_id` is the set's owner, denormalised so "what is due for this student" is one indexed
    range over `(user_id, due_at)` rather than a join through every set they own.
    """

    __tablename__ = "card_schedules"
    __table_args__ = (
        ForeignKeyConstraint(["card_id"], ["cards.id"], name="fk_card_schedules_card_id_cards"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_card_schedules_user_id_users"),
        Index("ix_card_schedules_user_id_due_at", "user_id", "due_at"),
    )

    card_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    state: Mapped[CardScheduleState] = mapped_column(
        native_enum(CardScheduleState, "card_schedule_state"), nullable=False
    )
    step: Mapped[int | None] = mapped_column(Integer, default=None)
    """The learning or relearning step the card is on; null in review."""
    stability: Mapped[float | None] = mapped_column(Float, default=None)
    difficulty: Mapped[float | None] = mapped_column(Float, default=None)
    due_at: Mapped[datetime] = mapped_column(nullable=False)
    last_reviewed_at: Mapped[datetime] = mapped_column(nullable=False)
    reps: Mapped[int] = mapped_column(Integer, nullable=False)
    """How many reviews the card has had since scheduling began."""
    lapses: Mapped[int] = mapped_column(Integer, nullable=False)
    """How many times the card was forgotten once it had reached review."""


# ---------------------------------------------------------------------------- Export ---


class ExportSubjectKind(StrEnum):
    """What §16.4's export table calls "produced by" — the backend object an export
    renders (§16.4)."""

    DOCUMENT = "document"
    """A Writer document — DOCX/PDF for a `doc`, CSV/XLSX for a `sheet`, PDF/PPTX for
    `slides` (§16.2, §16.4)."""

    LIBRARY_ITEM = "library_item"
    """A saved source or passage — BibTeX/RIS (§16.1, §16.4)."""

    LIBRARY_ITEMS = "library_items"
    """Several saved sources at once, as one bibliography file — BibTeX/RIS (§16.1, §16.4). The
    one kind whose subject is a list (`Export.subject_ids`) rather than one id."""

    CARD_SET = "card_set"
    """Flashcards or a quiz — CSV question/answer pairs (§16.3, §16.4)."""

    MESSAGE = "message"
    """One assistant message — a Deep Research report, a Council session's answer or an agent
    task's result posted to a thread — DOCX/PDF (§16.4). Not a chat answer in the ordinary
    sense, which is never exported (§16.4's table marks it "— (in-conversation)")."""

    COUNCIL_SESSION = "council_session"
    """A Council deliberation's synthesis — DOCX/PDF, synthesis only by default
    (§13.3, §16.4)."""


class ExportFormat(StrEnum):
    DOCX = "docx"
    PDF = "pdf"
    XLSX = "xlsx"
    PPTX = "pptx"
    CSV = "csv"
    BIBTEX = "bibtex"
    RIS = "ris"


class ExportStatus(StrEnum):
    """Where one export is in its lifecycle (§16.4).

    The same four-state shape ingestion and Deep Research already use — `ready` is the only
    state that may be downloaded, and `failed` carries a reason rather than a generic error —
    plus `expired`, which is a fifth state for a reason the others cannot express.
    """

    PENDING = "pending"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"
    EXPIRED = "expired"
    """Rendered, and no longer downloadable: past its retention, or its object is gone. Distinct
    from `failed` because nothing went wrong — the artifact is regenerable and the client's
    next move is to ask for it again (`POST /v1/exports/{id}/regenerate`)."""


class Export(Base, UserScopedMixin):
    """§4.2's `exports`: one rendered artifact, regenerable and short-lived (§16.4,
    §4.3).

    `storage_key` points into `exp/`, which the bucket's own lifecycle rule expires after
    seven days (`eulen/data/objects.py`) — the object goes on the bucket's schedule, and this
    row is what tells a client when, and how to ask for another.

    **`storage_key` is this row's own object, not a content address.** See
    `eulen/data/objects.py`'s `named_key`: an expired object's clock is per-row, which a
    shared content address cannot express. That is what makes `expires_at` below a fact
    rather than an estimate.
    """

    __tablename__ = "exports"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_exports_user_id_users"),
        Index("ix_exports_user_id_created_at", "user_id", "created_at"),
        # What the recovery sweep reads: the non-terminal rows that have sat too long, and the
        # ready ones past their retention (`workspace/jobs.sweep_exports`).
        Index("ix_exports_status_status_changed_at", "status", "status_changed_at"),
        # Exactly one way of naming the subject: one id, or — for `library_items` — a list.
        CheckConstraint(
            "(subject_id IS NULL) <> (subject_ids IS NULL)", name="one_subject_reference"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    subject_kind: Mapped[ExportSubjectKind] = mapped_column(
        native_enum(ExportSubjectKind, "export_subject_kind"), nullable=False
    )
    subject_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The one object exported, for every kind but `library_items`; null for that one."""
    subject_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), default=None
    )
    """The Library items a `library_items` export renders, in the order asked for; null for
    every other kind."""
    format: Mapped[ExportFormat] = mapped_column(
        native_enum(ExportFormat, "export_format"), nullable=False
    )
    status: Mapped[ExportStatus] = mapped_column(
        native_enum(ExportStatus, "export_status"), nullable=False
    )
    storage_key: Mapped[str | None] = mapped_column(default=None)
    error_reason: Mapped[str | None] = mapped_column(default=None)
    """Why a `failed` export failed: an `eulen.workspace.exports.ExportErrorReason` code, never
    prose (migration 0071 converted the English this column held before)."""
    completed_at: Mapped[datetime | None] = mapped_column(default=None)
    expires_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the rendered object stops being downloadable: set when it is stored, a little before
    the bucket's own seven-day rule removes it (`eulen.workspace.exports.expiry_of`). What a
    client reads to say "this link lasts until", and what the sweep expires the row by."""

    status_changed_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)
    """When `status` last changed: how long a row has sat `pending` (never dispatched, or
    dispatched and lost) or `processing` (a worker that died), which is what recovery reads."""

    attempts: Mapped[int] = mapped_column(Integer, server_default=sql_text("0"), nullable=False)
    """How many times a worker has begun rendering this row. Bounds recovery: a render that
    keeps killing its worker is failed with a reason rather than redispatched for ever."""


__all__ = [
    "Card",
    "CardAttempt",
    "CardAttemptScope",
    "CardKind",
    "CardSchedule",
    "CardScheduleState",
    "CardSet",
    "CardSetAttempt",
    "CardSetCreator",
    "CardSetKind",
    "CardSetSourceKind",
    "Document",
    "DocumentCitation",
    "DocumentEditRequest",
    "DocumentFeedback",
    "DocumentRevision",
    "EditRequestStatus",
    "EditorKind",
    "Export",
    "ExportFormat",
    "ExportStatus",
    "ExportSubjectKind",
    "LibraryIngestStatus",
    "LibraryItem",
    "LibraryItemKind",
    "PageRead",
    "ReadingPosition",
    "ReferenceFileImport",
    "ReferenceFileImportReason",
    "ReferenceFileImportStatus",
    "ReferenceImportRecord",
    "ReferenceManagerConnection",
    "ReferenceManagerVendor",
    "RevisionOrigin",
]
