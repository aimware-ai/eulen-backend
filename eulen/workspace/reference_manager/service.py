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

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.knowledge import corpus
from eulen.knowledge.external.preprints import is_preprint
from eulen.knowledge.models import CorpusChunk, DocumentKind
from eulen.workspace import library
from eulen.workspace.indexing import Indexing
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
    normalise_doi,
    normalise_title,
)


@dataclass(frozen=True, slots=True)
class ImportResult:
    imported: int
    skipped_duplicates: int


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
    held = {
        key
        for stored in record.authors
        if (
            key := Author(
                given=stored.get("given", ""),
                family=stored.get("family", ""),
                literal=stored.get("literal", ""),
            ).family_key()
        )
    }
    return not wanted or not held or not wanted.isdisjoint(held)


_CONNECTED: Final = frozenset({ReferenceManagerVendor.ZOTERO, ReferenceManagerVendor.MENDELEY})
"""The vendors whose own item id names one item in a student's library for good. EndNote's
`rec-number` and BibTeX's citation key are only counters and labels within one file, and two
different exports reuse them."""


async def _same_record(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    entry: ImportedEntry,
    vendor: ReferenceManagerVendor,
) -> ReferenceImportRecord | None:
    """The record this one already is, for an entry with nothing to dedup it by (§16.1).

    Neither a DOI nor a title identifies it, yet a second sync of the same library must not add
    it again. A connected vendor's own item id does that exactly. A file export has no such id,
    so the same record uploaded again is recognised by being identical: a different untitled
    record differs in some field, and so is not mistaken for it. Neither key is a guess about
    what two records mean, which is what keeps this from re-creating the old behaviour of
    merging every untitled record a student has into the first.
    """
    if vendor in _CONNECTED:
        if not entry.vendor_item_id:
            return None
        same = ReferenceImportRecord.vendor_item_id == entry.vendor_item_id
    elif entry.raw:
        same = ReferenceImportRecord.raw_metadata == entry.raw
    else:
        return None
    found = await session.execute(
        select(ReferenceImportRecord)
        .where(
            ReferenceImportRecord.user_id == owner_user_id,
            ReferenceImportRecord.vendor == vendor,
            same,
        )
        .order_by(ReferenceImportRecord.id)
        .limit(1)
    )
    return found.scalars().first()


async def _existing(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    entry: ImportedEntry,
    doi: str | None,
    title: str,
) -> ReferenceImportRecord | None:
    """§16.1's dedup: by DOI first, then by normalised title+year where `_same_work` allows —
    both scoped to this student alone — and, for an entry that has no title to match on, by
    the identity of the record itself (`_same_record`)."""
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
    if not _is_title_key(title):
        return await _same_record(session, owner_user_id=owner_user_id, entry=entry, vendor=vendor)
    candidates = await session.execute(
        select(ReferenceImportRecord)
        .where(
            ReferenceImportRecord.user_id == owner_user_id,
            ReferenceImportRecord.normalised_title == title,
            ReferenceImportRecord.year == entry.year,
        )
        .order_by(ReferenceImportRecord.id)
    )
    return next(
        (
            record
            for record in candidates.scalars()
            if _same_work(record, doi=doi, authors=entry.authors)
        ),
        None,
    )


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


async def import_entries(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    vendor: ReferenceManagerVendor,
    entries: Sequence[ImportedEntry],
    max_entries: int,
    english_configuration: str,
    arabic_configuration: str,
    indexing: Indexing | None = None,
    preprints: Mapping[str, bool] | None = None,
) -> ImportResult:
    """Write every new entry as a Library item, skipping what this student already has
    (§16.1).

    The new entries are embedded together at the end, as one charged batch, through
    `indexing` (`eulen.workspace.indexing`); without it they are lexically rankable only.

    `preprints` is §22.4's record rung, already asked — a bare DOI to the registrant's verdict
    on it, looked up *before* the write rather than inside it, so an import that could not
    reach a registrant writes its rows with the generic label instead of failing (§22.4,
    §10.7). Absent, or silent about a DOI, the venue rung alone decides and the row is exactly
    what it would have been.
    """
    imported = 0
    written: list[CorpusChunk] = []
    skipped = 0
    now = datetime.now(UTC)

    for entry in entries[:max_entries]:
        normalised = normalise_title(entry.title)
        doi = normalise_doi(entry.doi)
        existing = await _existing(
            session,
            owner_user_id=owner_user_id,
            vendor=vendor,
            entry=entry,
            doi=doi,
            title=normalised,
        )
        if existing is not None:
            item = await _item_for_record(session, existing.id)
            if item is not None and item.deleted_at is not None:
                # **Removed, then synced again: it comes back as the same rows and ids** (§16.1).
                # Not a duplicate, and not a second copy either —
                # `uq_library_items_source_record_id` makes one imported record one Library entry,
                # so restoring that entry is the only correct answer. Counted as imported, because
                # the Library gained it back; nothing is re-embedded, since its chunks and vectors
                # never went anywhere.
                await library.restore_item(session, owner_user_id, item.id)
                imported += 1
                continue
            skipped += 1
            continue

        record = ReferenceImportRecord(
            id=uuid.uuid4(),
            user_id=owner_user_id,
            vendor=vendor,
            vendor_item_id=entry.vendor_item_id,
            doi=doi,
            normalised_title=normalised,
            year=entry.year,
            title=entry.title,
            authors=[
                {"given": author.given, "family": author.family, "literal": author.literal}
                for author in entry.authors
            ],
            venue=entry.venue,
            url=entry.url,
            abstract=entry.abstract,
            volume=entry.volume,
            issue=entry.issue,
            pages=entry.pages,
            publisher=entry.publisher,
            item_type=entry.item_type,
            raw_metadata=entry.raw,
        )
        session.add(record)
        await session.flush()

        document_id = uuid.uuid4()
        document = await corpus.add_document(
            session,
            kind=DocumentKind.PAPER,
            title=entry.title.strip()[:200] or "Untitled reference",
            language="",
            licence_cleared_at=now,
            owner_user_id=owner_user_id,
            # An imported arXiv or SSRN record is the same kind of source whichever way it
            # reached the Library, and is described as the preprint it is (§22.4). Both rungs
            # of `external.preprints` decide which records those are: the venue from the
            # identifier alone, and — where the venue is silent, as it is for a Zenodo deposit
            # under a general repository — the registrant's own record. `is True` is
            # deliberate: a DOI the registrant never spoke about is `None`, and silence must
            # not decide the label either way, so such a row is written exactly as before.
            preprint=doi is not None
            and (
                is_preprint(f"doi:{doi}") or (preprints is not None and preprints.get(doi) is True)
            ),
            document_id=document_id,
        )
        chunk = await corpus.add_chunk(
            session,
            document,
            body=_metadata_text(entry),
            order_index=0,
            english_configuration=english_configuration,
            arabic_configuration=arabic_configuration,
        )
        written.append(chunk)

        session.add(
            LibraryItem(
                id=document_id,
                user_id=owner_user_id,
                kind=LibraryItemKind.REFERENCE_IMPORT,
                title=document.title,
                source_record_id=record.id,
            )
        )
        imported += 1

    if indexing is not None:
        await indexing.embed(session, written)
    return ImportResult(imported=imported, skipped_duplicates=skipped)


__all__ = ["ImportResult", "import_entries"]
