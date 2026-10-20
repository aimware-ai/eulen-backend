"""A record of every page of a document, independent of its chunks (§10.3.3, §32.92).

**The defect this closes is a record that could not exist.** §10.3.3 flags rather than deletes,
and its flags live on chunks; a page that read as nothing has no chunk, so `sparse_page` was never
written for it and the page was absent from everything the corpus keeps. Comments said such a
page "is flagged"; `chunk()` of two empty pages is `()`. The first half of this module holds the
rule without a database; the second holds it against real Postgres, where the rows are written,
replaced and removed with their document.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import pytest
from sqlalchemy import select

from eulen.data.engine import Database
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion import chunking, pages
from eulen.knowledge.ingestion.batch import BookLibraryIngestor
from eulen.knowledge.ingestion.parsers import (
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.quality import QualityFlag
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.models import CorpusDocument, CorpusDocumentPage, DocumentKind
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf, imageless_pdf
from tests.eulen.knowledge.ingestion.test_batch import (
    LINES,
    MANIFEST_KEY,
    FakeStorage,
    _manifest,
    _record,
)
from tests.eulen.knowledge.ingestion.test_batch import _ingestor as _batch_ingestor

PROSE = (
    "The mitochondrion is the organelle responsible for cellular respiration in eukaryotic "
    "cells, producing most of the chemical energy the cell requires. Chloroplasts capture "
    "light and convert it into carbohydrate stored as starch in the stroma."
)
RECT = Rect(top=0.1, left=0.1, width=0.5, height=0.1)


def _page(number: int, text: str = PROSE) -> ParsedPage:
    block = ParsedBlock(text=text, page=number, bbox=RECT)
    return ParsedPage(number=number, blocks=(block,) if text else ())


def _document(
    *parsed: ParsedPage, page_count: int | None = None, **kwargs: object
) -> ParsedDocument:
    return ParsedDocument(pages=tuple(parsed), page_count=page_count, **kwargs)  # type: ignore[arg-type]


# ------------------------------------------------------------------- the rule ---


def test_a_page_that_read_as_nothing_is_a_record_flagged_sparse() -> None:
    """The case the table exists for: no chunk, and still a row that says so."""
    document = _document(_page(1), _page(2, ""), _page(3), page_count=3, born_digital=False)

    records = pages.page_records(document, language="en", ocr_pages=(1, 2, 3))

    assert [record.page for record in records] == [1, 2, 3]
    assert QualityFlag.SPARSE_PAGE in records[1].quality_flags
    assert records[1].character_count == 0
    assert {chunk.page for chunk in chunking.chunk(document, language="en")} == {1, 3}


def test_a_page_the_parse_never_mentioned_is_still_a_record() -> None:
    """The source has five pages and the parse returned two: the other three are rows too, so a
    document is never one page short without a record saying which."""
    document = _document(_page(2), _page(4), page_count=5)

    records = pages.page_records(document, language="en")

    assert [record.page for record in records] == [1, 2, 3, 4, 5]
    assert [QualityFlag.SPARSE_PAGE in record.quality_flags for record in records] == [
        True,
        False,
        True,
        False,
        True,
    ]


def test_an_unpaginated_source_has_no_page_records() -> None:
    """A Word file has no page 3; inventing rows for one would be the lie `page=None` avoids."""
    document = ParsedDocument(blocks=(ParsedBlock(text=PROSE),))

    assert pages.page_records(document, language="en") == ()


def test_a_paginated_source_whose_blocks_all_lost_their_rectangles_still_has_its_pages() -> None:
    """Text with no addressable page travels unpaginated (§10.4); the source still has pages."""
    document = ParsedDocument(blocks=(ParsedBlock(text=PROSE),), page_count=2)

    records = pages.page_records(document, language="en")

    assert [record.page for record in records] == [1, 2]
    assert all(QualityFlag.SPARSE_PAGE in record.quality_flags for record in records)


def test_a_page_record_and_its_chunks_never_disagree() -> None:
    """Computed by the same gate, so a page that earned a flag on its chunks earned it here."""
    garbled = ParsedPage(
        number=2, blocks=(ParsedBlock(text=PROSE, page=2, bbox=RECT),), replacement_ratio=0.9
    )
    document = _document(_page(1), garbled, page_count=2)

    records = {record.page: record for record in pages.page_records(document, language="en")}
    chunks = chunking.chunk(document, language="en")

    assert chunks
    for chunk in chunks:
        assert chunk.page is not None
        assert chunk.quality_flags == records[chunk.page].quality_flags
    assert QualityFlag.REPLACEMENT_CHARACTERS in records[2].quality_flags


def test_how_a_page_was_read_and_what_was_recovered_are_recorded() -> None:
    read = ParsedPage(
        number=2,
        blocks=(ParsedBlock(text=PROSE, page=2, bbox=RECT),),
        recovered_characters=len(PROSE),
    )
    document = _document(_page(1), read, page_count=2, born_digital=False)

    first, second = pages.page_records(document, language="en", ocr_pages=(2,))

    assert (first.from_ocr, first.recovered_characters) == (False, 0)
    assert (second.from_ocr, second.recovered_characters) == (True, len(PROSE))


def test_a_mixed_document_judges_each_page_by_who_read_it() -> None:
    """A page the structural parser read is not OCR output, however the document was labelled.

    §10.3.2's mixed case is one document read by two engines: `born_digital` is `False` for the
    document because any of it was scanned, and `ocr_pages` names the scanned ones. Gate 2 exists
    for a generative decoder's silent repetition collapse (§10.3.3), so it runs on the pages an
    engine read and not on the native ones — a textbook's repeated worked example is real
    repetition in a text layer. Judging every page by the document-wide flag marks the native
    ones for a failure mode they cannot have, and the record then disagrees with the chunks cut
    from the same page, which is the invariant this table exists to hold.
    """
    repeated = "the same worked example appears again here in this textbook page. " * 8
    document = _document(
        _page(1, repeated),
        _page(2, PROSE),
        _page(3, repeated),
        page_count=3,
        born_digital=False,
    )

    records = {
        record.page: record
        for record in pages.page_records(document, language="en", ocr_pages=(3,))
    }
    chunks = chunking.chunk(document, language="en", ocr_pages=(3,))

    assert [records[number].from_ocr for number in (1, 2, 3)] == [False, False, True]
    assert QualityFlag.REPETITION_COLLAPSE not in records[1].quality_flags
    assert QualityFlag.REPETITION_COLLAPSE in records[3].quality_flags
    assert chunks
    for piece in chunks:
        assert piece.page is not None
        assert piece.quality_flags == records[piece.page].quality_flags


def test_a_flag_added_to_the_chunks_afterwards_is_added_to_the_page_once() -> None:
    document = _document(_page(1, ""), page_count=1)

    (record,) = pages.page_records(
        document,
        language="en",
        extra_flags=(QualityFlag.LOW_EXTRACTION_CONFIDENCE, QualityFlag.SPARSE_PAGE),
    )

    assert record.quality_flags == (QualityFlag.SPARSE_PAGE, QualityFlag.LOW_EXTRACTION_CONFIDENCE)


# --------------------------------------------- through the pipeline, no database ---


class _OcrThatLosesPageTwo:
    name = "counting"

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        return ParsedDocument(
            pages=tuple(
                _page(image.number, "" if image.number == 2 else PROSE) for image in images
            ),
            engine=self.name,
            born_digital=False,
        )


def test_a_scan_whose_second_page_ocr_read_as_nothing_still_records_it() -> None:
    from tests.eulen.knowledge.ingestion.test_pipeline_closure import StubPaged

    pipeline = Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(3)}, ocr_engine=_OcrThatLosesPageTwo()
    )

    extraction = pipeline.extract(imageless_pdf(3), declared_mime="application/pdf")

    assert {chunk.page for chunk in extraction.chunks} == {1, 3}
    assert [record.page for record in extraction.pages] == [1, 2, 3]
    assert extraction.pages[1].quality_flags == (QualityFlag.SPARSE_PAGE,)
    assert all(record.from_ocr for record in extraction.pages)


def test_a_born_digital_pdf_records_each_page_as_read_in_place() -> None:
    from tests.eulen.knowledge.ingestion.test_pipeline_closure import ENGLISH, StubPaged

    pipeline = Pipeline(parsers={IngestionRoute.PAGED: StubPaged(2)})

    extraction = pipeline.extract(
        born_digital_pdf(ENGLISH, pages=2), declared_mime="application/pdf"
    )

    assert [record.page for record in extraction.pages] == [1, 2]
    assert not any(record.from_ocr for record in extraction.pages)


# ------------------------------------------------------- against real Postgres ---


async def _document_row(database: Database) -> uuid.UUID:
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Notes",
            language="en",
            licence_cleared_at=None,
        )
        return document.id


async def test_records_are_written_read_back_in_order_and_replaced_by_a_re_read(
    database: Database,
) -> None:
    identifier = await _document_row(database)
    first = pages.page_records(_document(_page(1), _page(2, ""), page_count=2), language="en")
    second = pages.page_records(
        _document(_page(1), _page(2), _page(3), page_count=3), language="en"
    )

    async with database.session() as session:
        await pages.replace(session, identifier, first)
    async with database.session() as session:
        written = await pages.read(session, identifier)
    assert [(row.page, row.quality_flags) for row in written] == [
        (1, []),
        (2, [QualityFlag.SPARSE_PAGE.value]),
    ]

    async with database.session() as session:
        await pages.replace(session, identifier, second)
    async with database.session() as session:
        replaced = await pages.read(session, identifier)
    assert [row.page for row in replaced] == [1, 2, 3]
    assert all(row.quality_flags == [] for row in replaced)


async def test_a_document_ingested_before_the_table_has_no_rows_which_means_not_recorded(
    database: Database,
) -> None:
    identifier = await _document_row(database)

    async with database.session() as session:
        assert await pages.read(session, identifier) == []


async def test_removing_a_document_removes_its_page_records_first(database: Database) -> None:
    """`corpus_document_pages` holds a foreign key onto the document, so the one path that
    destroys a document's content has to take the rows with it or the delete fails."""
    identifier = await _document_row(database)
    records = pages.page_records(_document(_page(1), page_count=1), language="en")
    async with database.session() as session:
        await pages.replace(session, identifier, records)

    async with database.session() as session:
        await lifecycle.purge(session, identifier)
        document = await session.get(CorpusDocument, identifier)
        assert document is not None
        await session.delete(document)

    async with database.session() as session:
        remaining = (
            await session.execute(
                select(CorpusDocumentPage).where(CorpusDocumentPage.document_id == identifier)
            )
        ).scalars()
        assert list(remaining) == []


async def test_a_page_number_below_one_and_a_negative_count_are_refused_by_the_schema(
    database: Database,
) -> None:
    from sqlalchemy.exc import IntegrityError

    identifier = await _document_row(database)

    for bad in ({"page": 0, "character_count": 0}, {"page": 1, "character_count": -1}):
        with pytest.raises(IntegrityError):
            async with database.session() as session:
                session.add(CorpusDocumentPage(document_id=identifier, **bad))


async def test_a_book_run_records_every_page_and_replaces_them_on_a_re_read(
    database: Database,
) -> None:
    """Through the real batch writer: a two-page scan whose second page OCR could not read
    leaves a chunk for page 1 only, and a record for both."""
    from tests.eulen.knowledge.ingestion.test_pipeline_closure import StubPaged

    identifier = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": imageless_pdf(2)}
    )
    pipeline = Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(2)}, ocr_engine=_OcrThatLosesPageTwo()
    )
    ingestor = BookLibraryIngestor(
        database=database,
        storage=storage,  # type: ignore[arg-type]
        pipeline=pipeline,
        manifest_key=MANIFEST_KEY,
        english_configuration="english",
        arabic_configuration="arabic",
    )

    report = await ingestor.run()

    assert report.ingested == 1
    async with database.session() as session:
        written = await pages.read(session, identifier)
    assert [(row.page, row.from_ocr, row.character_count > 0) for row in written] == [
        (1, True, True),
        (2, True, False),
    ]
    assert written[1].quality_flags == [QualityFlag.SPARSE_PAGE.value]
    assert written[0].quality_flags == []


async def test_a_born_digital_book_run_records_its_pages_in_place(database: Database) -> None:
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record()),
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES, pages=2),
        }
    )

    report = await _batch_ingestor(database, storage).run()

    assert report.ingested == 1
    async with database.session() as session:
        written = await pages.read(session, uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001"))
    assert [(row.page, row.from_ocr) for row in written] == [(1, False), (2, False)]
