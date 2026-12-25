"""Turning `ImportedEntry` rows into `library_items` and `reference_import_records`,
deduplicated by DOI then by normalised title+year (§16.1, §32.53).

**One write path for every vendor.** Zotero, Mendeley and file import each produce
`ImportedEntry` (`entries.py`); this module is the one place that decides whether an
entry is new, and the one place that writes both tables when it is. A second write path
per vendor is how the dedup rule would end up enforced twice, inconsistently.

**A reference-import item is a `corpus_documents` row of kind `paper`** (§16.1), with one
chunk holding its own metadata — title, authors, venue, DOI — because that is the whole
of what an import call returns. No full text exists to chunk, and a document with no
chunk at all is a document the personal-material rung can never surface even when a turn
scopes to it directly; a metadata chunk is the honest middle ground between inventing
content and leaving the item unretrievable.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.data.engine import storable
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.external.preprints import is_preprint
from eulen.knowledge.models import CorpusDocument, DocumentKind
from eulen.workspace import library
from eulen.workspace.models import (
    LibraryItem,
    LibraryItemKind,
    ReferenceImportRecord,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager.entries import (
    UNTITLED,
    Author,
    ImportedEntry,
    canonical_type,
    normalise_doi,
    normalise_title,
    stored_names,
)


@dataclass(frozen=True, slots=True)
class ImportResult:
    imported: int
    skipped_duplicates: int
    items: tuple[uuid.UUID, ...] = ()
    """The Library items the entries are, new and already there."""


def _is_title_key(normalised_title: str) -> bool:
    """Whether a normalised title identifies a work: it is not empty and not the placeholder an
    adapter writes for a record that has none (`entries.UNTITLED`)."""
    return bool(normalised_title) and normalised_title != normalise_title(UNTITLED)


def _same_work(
    record: ReferenceImportRecord, *, doi: str | None, authors: Sequence[Author]
) -> bool:
    """Whether a record that shares an entry's title and year is that entry's work.

    Two checks, and each only vetoes. **A DOI names one work**, so two records that each carry
    one and differ are two works however alike their titles — Shannon's 1948 paper has a DOI per
    part, and a title and year are shared by every edition and part of a work. And **a title does
    not name an author**: "Introduction" (2020) from two books is two records, so when both sides
    list authors they must share a family name. Where either side has no DOI, or no authors, the
    check has nothing to veto with and title and year decide, as §16.1 states.
    """
    # Read through the canonicaliser, because a row written before it learned every resolver
    # spelling may hold one the incoming value no longer shares.
    held_doi = normalise_doi(record.doi)
    if doi is not None and held_doi is not None and held_doi != doi:
        return False
    wanted = {key for author in authors if (key := author.family_key())}
    held = {key for author in stored_names(record.authors) if (key := author.family_key())}
    return not wanted or not held or not wanted.isdisjoint(held)


_CONNECTED: Final = frozenset({ReferenceManagerVendor.ZOTERO, ReferenceManagerVendor.MENDELEY})
"""The vendors whose own item id names one item in a student's library for good. EndNote's
`rec-number` and BibTeX's citation key are only counters and labels within one file, and two
different exports reuse them."""


def _identity(said: str | Mapping[str, Any] | None) -> str:
    """A vendor's own item id, or all that a file says of a record, as one key: the same whether it
    is read from the source or from the database. Empty where there is nothing to know it by."""
    if not said:
        return ""
    return hashlib.sha256(json.dumps(storable(said), sort_keys=True).encode()).hexdigest()


async def _known(
    session: AsyncSession, owner_user_id: uuid.UUID, vendor: ReferenceManagerVendor
) -> dict[str, uuid.UUID]:
    """The student's records from `vendor` by their `_identity`, for an entry neither its DOI nor
    its title finds (§16.1).

    It may have neither, or the student may have corrected them since, yet a second sync of the
    same library must not add it again. A connected vendor's own item id does that exactly. A
    file export has no such id, so the same record uploaded again is recognised by being
    identical: a different untitled record differs in some field, and so is not mistaken for it.
    Neither key is a guess about what two records mean, which is what keeps every untitled record
    a student has from being merged into the first.

    Read once for a run: asked for each entry, it would compare every entry of a file with every
    record of the library.
    """
    said = (
        ReferenceImportRecord.vendor_item_id
        if vendor in _CONNECTED
        else ReferenceImportRecord.raw_metadata
    )
    rows = await session.execute(
        select(said, ReferenceImportRecord.id).where(
            ReferenceImportRecord.user_id == owner_user_id,
            ReferenceImportRecord.vendor == vendor,
        )
    )
    return {_identity(stated): record_id for stated, record_id in rows if stated}


async def _existing(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    entry: ImportedEntry,
    doi: str | None,
    title: str,
    known: uuid.UUID | None,
) -> ReferenceImportRecord | None:
    """§16.1's dedup: by DOI first, then by normalised title+year where `_same_work` allows,
    and last the record the entry is known to be (`_known`) — each scoped to this student
    alone."""
    if doi is not None:
        found = await session.execute(
            select(ReferenceImportRecord).where(
                ReferenceImportRecord.user_id == owner_user_id,
                ReferenceImportRecord.doi == doi,
            )
        )
        row = found.scalars().first()
        if row is not None:
            return row
    if _is_title_key(title):
        candidates = await session.execute(
            select(ReferenceImportRecord)
            .where(
                ReferenceImportRecord.user_id == owner_user_id,
                ReferenceImportRecord.normalised_title == title,
                ReferenceImportRecord.year == entry.year,
            )
            .order_by(ReferenceImportRecord.id)
        )
        for record in candidates.scalars():
            if _same_work(record, doi=doi, authors=entry.authors):
                return record
    return None if known is None else await session.get(ReferenceImportRecord, known)


async def _item_for_record(session: AsyncSession, record_id: uuid.UUID) -> LibraryItem | None:
    """The Library entry this bibliographic record backs, live or removed.

    Read without a `deleted_at` filter on purpose: the caller has to be able to tell "already
    imported and still here" (a duplicate) from "imported and since removed" (an entry to bring
    back), and those are the same row.
    """
    found = await session.execute(
        select(LibraryItem).where(LibraryItem.source_record_id == record_id)
    )
    return found.scalars().first()


def _metadata_text(entry: ImportedEntry) -> str:
    lines = [entry.title]
    if entry.authors:
        lines.append(", ".join(author.display() for author in entry.authors if author.display()))
    venue_line = entry.venue or ""
    if entry.year is not None:
        venue_line = f"{venue_line} ({entry.year})".strip()
    if venue_line:
        lines.append(venue_line)
    if entry.abstract:
        # The abstract is the richest retrieval text an import has: a metadata-only chunk is
        # what makes a paper findable by what it is about, not only by its title (§16.1).
        lines.append(entry.abstract)
    if entry.doi:
        lines.append(f"DOI: {entry.doi}")
    return "\n".join(line for line in lines if line)


async def one_import_at_a_time(session: AsyncSession, owner_user_id: uuid.UUID) -> None:
    """Make a student's reference writes take turns, until this transaction ends.

    Deduplication reads what is already there and then writes, so two writes for one student
    that overlap — the sync a connection starts and one the student asks for, or a retry that
    started while the first attempt was still working — each find nothing and each write the same
    references. A transaction-scoped advisory lock keyed on the student orders them: the second
    waits, then finds the first's rows and skips them. Other students are not delayed.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"reference-import:{owner_user_id}"},
    )


@dataclass(frozen=True, slots=True)
class SavedEntry:
    """What became of one entry."""

    item: LibraryItem | None
    outcome: library.SaveOutcome


def _item_title(title: str) -> str:
    return title.strip()[:200] or "Untitled reference"


def _people(names: Sequence[Author]) -> list[dict[str, Any]]:
    return [{"given": name.given, "family": name.family, "literal": name.literal} for name in names]


def _labelled_preprint(doi: str | None, preprints: Mapping[str, bool] | None) -> bool:
    """Whether the work a DOI names is described as the preprint it is (§22.4).

    An arXiv or SSRN record is the same kind of source whichever way it reached the Library.
    Both rungs of `external.preprints` decide which records those are: the venue from the
    identifier alone, and — where the venue is silent, as it is for a Zenodo deposit under a
    general repository — the registrant's own record. `is True` is deliberate: a DOI the
    registrant never spoke about is `None`, and silence must not decide the label either way.
    """
    return doi is not None and (
        is_preprint(f"doi:{doi}") or (preprints is not None and preprints.get(doi) is True)
    )


def _describe(record: ReferenceImportRecord, entry: ImportedEntry) -> None:
    """Write every field `entry` states onto `record`, and clear every one it does not."""
    record.doi = normalise_doi(entry.doi)
    record.normalised_title = normalise_title(entry.title)
    record.year = entry.year
    record.title = entry.title
    record.authors = _people(entry.authors)
    record.venue = entry.venue
    record.url = entry.url
    record.abstract = entry.abstract
    record.volume = entry.volume
    record.issue = entry.issue
    record.pages = entry.pages
    record.publisher = entry.publisher
    record.place = entry.place
    record.edition = entry.edition
    record.editors = _people(entry.editors)
    record.published_on = entry.published_on
    record.accessed_on = entry.accessed_on


async def save_entry(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    vendor: ReferenceManagerVendor | None,
    entry: ImportedEntry,
    english_configuration: str,
    arabic_configuration: str,
    preprints: Mapping[str, bool] | None = None,
    known: uuid.UUID | None = None,
) -> SavedEntry:
    """Write one entry as a Library item, or find the one the student already has (§16.1).

    `vendor` is `None` for a reference the student added themselves, and `known` the record an
    import knows the entry to be (`_known`). The caller holds `one_import_at_a_time`.
    """
    doi = normalise_doi(entry.doi)
    existing = await _existing(
        session,
        owner_user_id=owner_user_id,
        entry=entry,
        doi=doi,
        title=normalise_title(entry.title),
        known=known,
    )
    if existing is not None:
        item = await _item_for_record(session, existing.id)
        if item is not None and item.deleted_at is not None:
            # **Removed, then saved again: it comes back as the same rows and ids** (§16.1).
            # Not a duplicate, and not a second copy either —
            # `uq_library_items_source_record_id` makes one imported record one Library entry,
            # so restoring that entry is the only correct answer. Its chunks and vectors never
            # went anywhere.
            await library.restore_item(session, owner_user_id, item.id)
            return SavedEntry(item=item, outcome="restored")
        return SavedEntry(item=item, outcome="existing")

    record = ReferenceImportRecord(
        id=uuid.uuid4(),
        user_id=owner_user_id,
        vendor=vendor,
        vendor_item_id=entry.vendor_item_id,
        item_type=entry.item_type,
        raw_metadata=entry.raw,
    )
    _describe(record, entry)
    session.add(record)
    await session.flush()

    document_id = uuid.uuid4()
    document = await corpus.add_document(
        session,
        kind=DocumentKind.PAPER,
        title=_item_title(entry.title),
        language="",
        licence_cleared_at=datetime.now(UTC),
        owner_user_id=owner_user_id,
        preprint=_labelled_preprint(doi, preprints),
        document_id=document_id,
    )
    await corpus.add_chunk(
        session,
        document,
        body=_metadata_text(entry),
        order_index=0,
        english_configuration=english_configuration,
        arabic_configuration=arabic_configuration,
    )
    item = LibraryItem(
        id=document_id,
        user_id=owner_user_id,
        kind=LibraryItemKind.REFERENCE_IMPORT,
        title=document.title,
        source_record_id=record.id,
    )
    session.add(item)
    await session.flush()
    return SavedEntry(item=item, outcome="created")


async def edit_entry(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    item_id: uuid.UUID,
    entry: ImportedEntry,
    english_configuration: str,
    arabic_configuration: str,
    preprints: Mapping[str, bool] | None = None,
) -> LibraryItem:
    """Correct a reference's own fields; `not_found` for an item that is not one.

    The item keeps a title the student gave it, and follows the reference's where it had that. What
    the source sent stays in `raw_metadata`, and a later sync skips the record as one it already
    has (`_known`), so a correction is never overwritten. The text it is found by is replaced: the
    old passage stays resolvable for an answer that quoted it (`lifecycle.supersede`), and the new
    one is still to be embedded."""
    item = await library.get_item(session, owner_user_id, item_id)
    record = (
        await session.get(ReferenceImportRecord, item.source_record_id, with_for_update=True)
        if item.source_record_id is not None
        else None
    )
    document = await session.get(CorpusDocument, item.id)
    if record is None or document is None:
        raise errors.not_found()
    before = _metadata_text(_stored_entry(record))
    held_doi = normalise_doi(record.doi)
    if item.title == _item_title(record.title):
        item.title = _item_title(entry.title)
    if canonical_type(record.item_type) is not canonical_type(entry.item_type):
        # A source's own word says more than Eulen's (`mastersthesis`), so it stays while true.
        record.item_type = entry.item_type
    _describe(record, entry)
    if record.doi != held_doi:
        document.preprint = _labelled_preprint(record.doi, preprints)
    document.title = _item_title(entry.title)
    body = _metadata_text(entry)
    if body != before:
        await lifecycle.supersede(session, document.id)
        await corpus.add_chunk(
            session,
            document,
            body=body,
            order_index=0,
            english_configuration=english_configuration,
            arabic_configuration=arabic_configuration,
        )
    await session.flush()
    return item


def _stored_entry(record: ReferenceImportRecord) -> ImportedEntry:
    """The fields `_metadata_text` reads, from the record as it stands."""
    return ImportedEntry(
        title=record.title,
        authors=stored_names(record.authors),
        year=record.year,
        doi=record.doi,
        venue=record.venue,
        abstract=record.abstract,
    )


async def import_entries(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    entries: Sequence[ImportedEntry],
    max_entries: int,
    english_configuration: str,
    arabic_configuration: str,
    preprints: Mapping[str, bool] | None = None,
) -> ImportResult:
    """Write every new entry as a Library item, skipping what this student already has
    (§16.1).

    What it wrote is lexically rankable until the caller, having committed it, has it embedded
    (`eulen.workspace.indexing`).

    `preprints` is §22.4's record rung, already asked — a bare DOI to the registrant's verdict
    on it, looked up *before* the write rather than inside it, so an import that could not
    reach a registrant writes its rows with the generic label instead of failing (§22.4,
    §10.7). Absent, or silent about a DOI, the venue rung alone decides and the row is exactly
    what it would have been.
    """
    imported = 0
    skipped = 0
    items: list[uuid.UUID] = []
    known = await _known(session, owner_user_id, vendor)

    for entry in entries[:max_entries]:
        identity = _identity(entry.vendor_item_id if vendor in _CONNECTED else entry.raw)
        saved = await save_entry(
            session,
            owner_user_id=owner_user_id,
            vendor=vendor,
            entry=entry,
            english_configuration=english_configuration,
            arabic_configuration=arabic_configuration,
            preprints=preprints,
            known=known.get(identity),
        )
        if saved.outcome == "existing":
            skipped += 1
        else:
            imported += 1
        if saved.item is not None:
            items.append(saved.item.id)
            if identity and saved.item.source_record_id is not None:
                known[identity] = saved.item.source_record_id
    return ImportResult(imported=imported, skipped_duplicates=skipped, items=tuple(items))


__all__ = [
    "ImportResult",
    "SavedEntry",
    "edit_entry",
    "import_entries",
    "one_import_at_a_time",
    "save_entry",
]
