"""What is known about each page of a document, kept independent of its chunks (§10.3.3, §32.92).

**A flag that rides on a chunk cannot describe a page that has none.** §10.3.3's discipline is
flag rather than delete, and its flags live in `corpus_chunks.quality_flags`; a page that read as
nothing - a blank scan, a page OCR returned no text for - yields no chunk, so the flag meant to
say so (`sparse_page`) had nowhere to be written, and the page vanished from every record the
corpus keeps. Comments across the ingestion code said such a page "is flagged"; none was, and
`chunk()` of two empty pages is `()`.

`corpus_document_pages` is the record that does not depend on that: one row for **every page of a
paginated document**, written beside its chunks, saying what the page measured as and how it
was read. It is traceability and completeness, not ranking: a chunk's flags still decide how it
ranks (`ranking.QUALITY_FLAG_PENALTY`), and nothing here is read at retrieval. A document
ingested before this record existed has no rows, which means "not recorded", never "no pages".
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.knowledge.ingestion.parsers import ParsedDocument, ParsedPage
from eulen.knowledge.ingestion.quality import (
    DEFAULT_THRESHOLDS,
    GateThresholds,
    QualityFlag,
    flags_for_page,
)
from eulen.knowledge.models import CorpusDocumentPage


@dataclass(frozen=True, slots=True)
class PageRecord:
    """One page of a paginated document: what it measured as and how it was read."""

    page: int
    character_count: int
    quality_flags: tuple[QualityFlag, ...]
    from_ocr: bool
    """Whether an OCR engine read this page (including a page the structural parser failed on)."""

    recovered_characters: int = 0
    """Characters the layout stage dropped and the text layer supplied (§32.91)."""

    @property
    def flag_values(self) -> tuple[str, ...]:
        return tuple(flag.value for flag in self.quality_flags)


def page_records(
    document: ParsedDocument,
    *,
    language: str | None,
    ocr_pages: Collection[int] | None = None,
    extra_flags: Sequence[QualityFlag] = (),
    thresholds: GateThresholds = DEFAULT_THRESHOLDS,
) -> tuple[PageRecord, ...]:
    """A record for every page of `document`, those that produced no text included.

    The pages are the ones the parser returned and every number up to the source's own page
    count, so a page the parse never mentioned is a row too - an empty one, flagged `sparse_page`
    by the same gate that flags a thin page that did yield a chunk. Flags are computed exactly as
    `chunking.chunk` computes a chunk's (`extra_flags` being what the pipeline adds to chunks
    afterwards), so a page and its chunks never disagree.

    `ocr_pages` names the pages an OCR engine read, for a document read by two engines (§10.3.2's
    mixed case, whose `born_digital` is `False` for the whole of it). Without it, the document
    decides for every page alike - the rule `chunking.chunk` applies, and this signature mirrors
    so that the two cannot drift apart again. **A page is judged by who read it, not by how the
    document was labelled**: §10.3.3's repetition gate exists for a generative decoder's silent
    repetition collapse, and a textbook's repeated worked example is real repetition in a text
    layer, so a native page carries no flag for a failure mode it cannot have.

    An unpaginated source - a Word file - has no pages and gets no records. A paginated one whose
    every block lost its rectangle (`document.blocks` only) still has the pages its source
    counted, and gets a row for each.
    """
    if not document.pages and not document.page_count:
        return ()
    held = {page.number: page for page in document.pages}
    numbers = sorted({*held, *range(1, (document.page_count or 0) + 1)})
    records: list[PageRecord] = []
    for number in numbers:
        page = held.get(number) or ParsedPage(number=number)
        from_ocr = (not document.born_digital) if ocr_pages is None else number in ocr_pages
        flags = dict.fromkeys(
            (
                *flags_for_page(page, language=language, from_ocr=from_ocr, thresholds=thresholds),
                *extra_flags,
            )
        )
        records.append(
            PageRecord(
                page=number,
                character_count=page.character_count,
                quality_flags=tuple(flags),
                from_ocr=from_ocr,
                recovered_characters=page.recovered_characters,
            )
        )
    return tuple(records)


async def replace(
    session: AsyncSession, document_id: uuid.UUID, records: Sequence[PageRecord]
) -> None:
    """Make `records` the document's page records: a re-read replaces, it does not append."""
    await session.execute(
        delete(CorpusDocumentPage).where(CorpusDocumentPage.document_id == document_id)
    )
    session.add_all(
        CorpusDocumentPage(
            document_id=document_id,
            page=record.page,
            character_count=record.character_count,
            quality_flags=list(record.flag_values),
            from_ocr=record.from_ocr,
            recovered_characters=record.recovered_characters,
        )
        for record in records
    )


async def read(session: AsyncSession, document_id: uuid.UUID) -> list[CorpusDocumentPage]:
    """A document's page records in page order; empty for one ingested before they existed."""
    found = await session.execute(
        select(CorpusDocumentPage)
        .where(CorpusDocumentPage.document_id == document_id)
        .order_by(CorpusDocumentPage.page)
    )
    return list(found.scalars())


__all__ = ["PageRecord", "page_records", "read", "replace"]
