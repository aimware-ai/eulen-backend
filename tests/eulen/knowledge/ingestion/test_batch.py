"""The book-library pipeline against real Postgres (§10.3, §10.3.1, §29.3, plan §0.5).

**Three of Phase 9's verification items live here.**

1. *"The whole phase passes with an empty book library"* — proving the external dependency is
   genuinely non-blocking. A run against no manifest ingests nothing and reports a complete
   run, which is §10.1.1's hierarchy making an absent corpus ordinary fallback.
2. *"An uncleared document can never be returned to a student"* — asserted against the **real
   ranking query** rather than against a double, because `ranking.eligible` takes no parameter
   that could turn the gate off and the only way to prove it applies is to run the query that
   would return the row if it did not.
3. *"Born-digital documents consume no OCR budget"* — counted across a whole run, in the
   report the batch entry point returns.

Against real Postgres because §29.3 requires it and because the licence gate is a property of
a query: a unit test over a stubbed repository would prove that the stub filters.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import select, text, update

from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.data.engine import Database
from eulen.data.objects import (
    StoragePrefix,
    StoredObject,
    sha256_digest,
)
from eulen.knowledge import lifecycle, ranking
from eulen.knowledge.corpus import Embedded, PageEmbedded
from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion import INGESTION_VERSION, apart
from eulen.knowledge.ingestion import batch as batch_module
from eulen.knowledge.ingestion.batch import (
    MAX_WARM_UP_ATTEMPTS,
    BatchReport,
    BookLibraryIngestor,
    WarmUp,
)
from eulen.knowledge.ingestion.manifest import parse_entry
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    OcrEngine,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.pipeline import ExtractionCancelledError, Pipeline
from eulen.knowledge.ingestion.plain import CitationParser, SpreadsheetParser, TextParser
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.structural import DoclingParser
from eulen.knowledge.models import (
    EMBEDDING_DIMENSIONS,
    VISUAL_EMBEDDING_DIMENSIONS,
    CorpusChunk,
    CorpusDocument,
    CorpusLexemeFrequency,
    CorpusLexemeTotal,
    CorpusPageEmbedding,
    CorpusPageImage,
    DocumentKind,
)
from tests.eulen.knowledge.ingestion.conftest import (
    born_digital_pdf,
    require_docling_models,
    scanned_pdf,
)

MANIFEST_KEY = "ingest/manifest.jsonl"

BOOK_ID = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001")

LINES = [
    "Cell Structure and Function",
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic",
    "cells. Chloroplasts capture light energy and convert it into chemical",
    "energy stored as carbohydrate, which the cell later respires.",
    "Ribosomes assemble polypeptides from messenger RNA templates.",
]


class FakeStorage:
    """An in-memory object store, standing in for §4.3's bucket.

    A double for *storage*, not for the pipeline: what this module measures is what the batch
    run does with what it finds, and a real R2 bucket would answer the same questions across a
    network for no additional confidence. `tests/eulen/data/test_objects.py` exercises the real
    client, including the listing and the multi-object delete this mirrors.

    **`put` mirrors the real one's content-addressing**: bytes already stored are a no-op that
    returns the key without a write (`ObjectStorage.put`), so `written` is what this run
    actually stored and not what it asked to store — which is the difference an idempotency
    assertion needs. `written_at` is the bucket's `LastModified`, kept per key, and a re-put of
    existing bytes does not move it, exactly as the real write path does not.
    """

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = dict(objects or {})
        self.fetched: list[str] = []
        self.written: list[str] = []
        self.written_at: dict[str, datetime] = {}

    def is_configured(self) -> bool:
        return True

    async def exists(self, key: str) -> bool:
        return key in self.objects

    async def get(self, key: str) -> bytes:
        self.fetched.append(key)
        return self.objects[key]

    async def put(self, prefix: Any, data: bytes, *, content_type: str) -> str:
        key = f"{prefix.value}{sha256_digest(data)}"
        if key in self.objects:
            return key
        self.objects[key] = data
        self.written.append(key)
        self.written_at[key] = datetime.now(UTC)
        return key

    async def list_objects(self, prefix: Any) -> AsyncIterator[StoredObject]:
        for key, written_at in sorted(self.written_at.items()):
            if key.startswith(prefix.value):
                yield StoredObject(key=key, written_at=written_at)

    async def delete_many(self, keys: Sequence[str]) -> int:
        removed = 0
        for key in keys:
            if self.objects.pop(key, None) is not None:
                removed += 1
                self.written_at.pop(key, None)
        return removed


def _stored_page_objects(storage: FakeStorage) -> set[str]:
    """The `page/` objects the fake bucket holds.

    The manifest and the source PDF live in the same fake, so an assertion about page renders
    has to say `page/` — which is also exactly what the sweep lists.
    """
    return {key for key in storage.objects if key.startswith(StoragePrefix.PAGE_IMAGE.value)}


def _pipeline(ocr: OcrEngine | None = None, *, ocr_batch_pages: int = 8) -> Pipeline:
    # Every book this module ingests is a PDF, and a PDF is what makes Docling resolve its
    # weights — so the asset is asked for once, here, before the parser the ingestor holds.
    require_docling_models()
    structural = DoclingParser()
    return Pipeline(
        parsers={
            IngestionRoute.PAGED: structural,
            IngestionRoute.STRUCTURAL: structural,
            IngestionRoute.SPREADSHEET: SpreadsheetParser(),
            IngestionRoute.TEXT: TextParser(),
            IngestionRoute.CITATION: CitationParser(),
        },
        ocr_engine=ocr,
        ocr_batch_pages=ocr_batch_pages,
    )


def _manifest(*records: dict[str, Any]) -> bytes:
    return "\n".join(json.dumps(record) for record in records).encode("utf-8")


def _record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "document_id": str(BOOK_ID),
        "storage_key": "src/uoj-bio-101.pdf",
        "title": "General Biology",
        "language": "en",
        "university": "University of Jordan",
        "major": "Biology",
    }
    record.update(overrides)
    return record


def _ingestor(database: Database, storage: FakeStorage) -> BookLibraryIngestor:
    return BookLibraryIngestor(
        database=database,
        storage=storage,  # type: ignore[arg-type]
        pipeline=_pipeline(),
        manifest_key=MANIFEST_KEY,
        english_configuration="english",
        arabic_configuration="arabic",
    )


# ---------------------------------------------- the phase passes with no corpus ---


async def test_a_run_with_no_manifest_completes_having_ingested_nothing(
    database: Database,
) -> None:
    """Plan §9's last verification item, and plan §0.5's whole point.

    §10.1.1's source-priority hierarchy makes an absent or incomplete book library **ordinary
    fallback rather than failure**, so a run against nothing is a complete run — not an error,
    not a crash, and not a reason the phase is unfinished.
    """
    report = await _ingestor(database, FakeStorage()).run()

    assert report.ingested == 0
    assert report.failed == 0
    assert report.chunks == 0


async def test_a_run_with_an_empty_manifest_completes(database: Database) -> None:
    storage = FakeStorage({MANIFEST_KEY: b"# the University of Jordan batch\n\n"})

    report = await _ingestor(database, storage).run()

    assert report.ingested == 0
    assert report.failed == 0


async def test_a_run_with_no_storage_configured_completes(database: Database) -> None:
    """A deployment that has not provisioned a bucket has no input, which is a fact about the
    deployment rather than a failure of the run."""

    class Unconfigured(FakeStorage):
        def is_configured(self) -> bool:
            return False

    report = await _ingestor(database, Unconfigured()).run()

    assert report.ingested == 0


# ------------------------------------------------------------------ a real ingest ---


async def test_a_manifest_entry_becomes_citable_chunks(database: Database) -> None:
    """The whole path: manifest line, object, sanitise, branch, parse, gate, chunk, write."""
    document = born_digital_pdf(LINES)
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record()),
            "src/uoj-bio-101.pdf": document,
        }
    )

    report = await _ingestor(database, storage).run()

    assert report.ingested == 1
    assert report.chunks > 0

    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
        assert stored is not None
        assert stored.kind is DocumentKind.BOOK
        assert stored.title == "General Biology"
        assert stored.born_digital

        chunks = (
            await session.execute(select(CorpusChunk).where(CorpusChunk.document_id == BOOK_ID))
        ).scalars()
        rows = list(chunks)

    assert rows
    assert all(row.page == 1 and row.bbox is not None for row in rows)
    assert all(row.search_vector is not None for row in rows)
    assert any("mitochondrion" in row.text for row in rows)


async def test_a_born_digital_corpus_consumes_no_ocr_budget(database: Database) -> None:
    """§10.3.2's verification item, counted across a whole run.

    §18.9 Group C names book-library OCR the largest single item on the platform-cost
    register; this is the number that says a run of born-digital documents paid none of it.
    """
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": born_digital_pdf(LINES)}
    )

    report = await _ingestor(database, storage).run()

    assert report.ocr_pages == 0


async def test_every_page_of_a_book_is_retained_for_citation_highlighting(
    database: Database,
) -> None:
    """§4.3's `page/`. A textbook's source PDF is never served to a student — the licence gate
    is about *use*, and handing them the scan would be the use it prevents — so a highlight has
    nothing to be drawn over unless the page image exists."""
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record()),
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES, pages=3),
        }
    )

    await _ingestor(database, storage).run()

    # Addressed by content, so this fixture's three pages — one text layer, repeated — rasterise
    # identically and share one object. What has to exist is a row per page, each naming an
    # object that is actually there: an object nothing names is one nothing can ever draw a
    # highlight over, and a row naming nothing is the same failure from the other side.
    stored_pages = _stored_page_objects(storage)
    assert len(stored_pages) == 1
    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(CorpusPageImage)
                    .where(CorpusPageImage.document_id == BOOK_ID)
                    .order_by(CorpusPageImage.page)
                )
            ).scalars()
        )
    assert [row.page for row in rows] == [1, 2, 3]
    assert {row.storage_key for row in rows} == set(stored_pages)


async def test_the_silo_is_resolved_through_the_same_matcher_onboarding_uses(
    database: Database,
) -> None:
    """§10.5, §5.4: a book and a student who arrive at "University of Jordan" by two different
    routes have to land in the same silo."""
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": born_digital_pdf(LINES)}
    )

    await _ingestor(database, storage).run()

    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
        assert stored is not None

    assert stored.university_id is not None
    assert stored.major_id is not None


async def test_an_unlabelled_book_lands_in_the_global_layer(database: Database) -> None:
    """§10.5's nulls are the fallback covering everything, which is what makes §4.4.4's
    degradation a ranking property rather than a gap."""
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record(university="", major="")),
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES),
        }
    )

    await _ingestor(database, storage).run()

    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
        assert stored is not None

    assert stored.university_id is None
    assert stored.major_id is None


# ------------------------------------------------------------------ the licence gate ---


async def test_an_uncleared_book_is_ingested_indexed_and_unreachable(
    database: Database,
) -> None:
    """§29.2's non-optional test, at the end of the pipeline that creates the row.

    §4.3.2's standing sourcing principle is enforced in the schema and the query rather than by
    process discipline: the document is ingested and indexed so it can be evaluated internally,
    and `ranking.eligible` filters it out of every student-facing query unconditionally.
    """
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": born_digital_pdf(LINES)}
    )

    await _ingestor(database, storage).run()

    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
        assert stored is not None
        assert stored.licence_cleared_at is None

        candidates = await ranking.lexical_arm(
            session,
            query="mitochondrion oxidative phosphorylation",
            configuration="english",
            kinds=(DocumentKind.BOOK,),
            user_id=None,
            document_ids=None,
            limit=10,
        )

    assert candidates == []


async def test_a_cleared_book_is_reachable(database: Database) -> None:
    """The other side of the same gate: clearance is what makes the corpus usable, and it comes
    from the manifest rather than from this backend."""
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record(licence_cleared_at="2026-01-05T00:00:00+00:00")),
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES),
        }
    )

    await _ingestor(database, storage).run()

    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
        assert stored is not None
        assert stored.licence_cleared_at == datetime(2026, 1, 5, tzinfo=UTC)

        candidates = await ranking.lexical_arm(
            session,
            query="mitochondrion oxidative phosphorylation",
            configuration="english",
            kinds=(DocumentKind.BOOK,),
            user_id=None,
            document_ids=None,
            limit=10,
        )

    assert candidates


async def test_clearance_landing_later_is_picked_up_by_a_re_run(database: Database) -> None:
    """A manifest is appended to as clearance lands, and a re-run is how the corpus catches up.

    This used to be skipped as "unchanged content", which made the whole clearance workflow a
    no-op for any book ingested before it was cleared: the book stayed unreachable for good.
    The content is unchanged, so nothing is re-read — re-OCRing a 900-page book to record a date
    would pay §18.9 Group C's largest item again for a column update — but the clearance is
    applied, and the very next student-facing query returns the book.
    """
    document = born_digital_pdf(LINES)
    digest = sha256_digest(document)
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record(content_sha256=digest)),
            "src/uoj-bio-101.pdf": document,
        }
    )
    ingestor = _ingestor(database, storage)

    await ingestor.run()
    writes_before = list(storage.written)
    storage.objects[MANIFEST_KEY] = _manifest(
        _record(content_sha256=digest, licence_cleared_at="2026-02-02T00:00:00+00:00")
    )
    second = await ingestor.run()

    assert second.updated == 1
    assert second.ingested == 0
    assert second.ocr_pages == 0
    assert storage.written == writes_before  # nothing was rendered or stored again
    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
        assert stored is not None
        assert stored.licence_cleared_at == datetime(2026, 2, 2, tzinfo=UTC)
        candidates = await ranking.lexical_arm(
            session,
            query="mitochondrion oxidative phosphorylation",
            configuration="english",
            kinds=(DocumentKind.BOOK,),
            user_id=None,
            document_ids=None,
            limit=10,
        )
    assert candidates


async def test_clearance_withdrawn_later_makes_the_book_unreachable_again(
    database: Database,
) -> None:
    """The gate is applied in both directions: a clearance the manifest no longer carries is a
    clearance that no longer exists, and the safe reading of a discrepancy is *not cleared*."""
    document = born_digital_pdf(LINES)
    digest = sha256_digest(document)
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(
                _record(content_sha256=digest, licence_cleared_at="2026-01-05T00:00:00+00:00")
            ),
            "src/uoj-bio-101.pdf": document,
        }
    )
    ingestor = _ingestor(database, storage)
    await ingestor.run()

    storage.objects[MANIFEST_KEY] = _manifest(_record(content_sha256=digest))
    second = await ingestor.run()

    assert second.updated == 1
    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
        assert stored is not None
        assert stored.licence_cleared_at is None
        candidates = await ranking.lexical_arm(
            session,
            query="mitochondrion oxidative phosphorylation",
            configuration="english",
            kinds=(DocumentKind.BOOK,),
            user_id=None,
            document_ids=None,
            limit=10,
        )
    assert candidates == []


async def test_a_title_or_silo_change_is_applied_without_reading_the_book_again(
    database: Database,
) -> None:
    document = born_digital_pdf(LINES)
    digest = sha256_digest(document)
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record(content_sha256=digest)), "src/uoj-bio-101.pdf": document}
    )
    ingestor = _ingestor(database, storage)
    await ingestor.run()

    storage.objects[MANIFEST_KEY] = _manifest(
        _record(content_sha256=digest, title="General Biology, 2nd edition")
    )
    second = await ingestor.run()

    assert second.updated == 1
    assert second.outcomes[0].reason == "title"
    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
    assert stored is not None
    assert stored.title == "General Biology, 2nd edition"


async def test_a_language_change_re_lexes_the_chunks_it_already_holds(
    database: Database,
) -> None:
    """Chunks are lexed under their document's language at write time, so correcting the
    language is not a column update only: the search vectors have to follow, or the document is
    findable by the words of the language it no longer claims to be in. The shared word counts
    follow with them, or the old language keeps words nothing carries and the new one lacks them.

    English to Arabic, because the other direction is a different event: an English PDF
    *declared* Arabic is judged page by page against that claim, found to have none of its
    script, and sent to OCR — it never reaches a re-lex at all.
    """
    document = born_digital_pdf(LINES)
    digest = sha256_digest(document)
    cleared = "2026-01-05T00:00:00+00:00"
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(
                _record(content_sha256=digest, language="en", licence_cleared_at=cleared)
            ),
            "src/uoj-bio-101.pdf": document,
        }
    )
    ingestor = _ingestor(database, storage)
    await ingestor.run()

    async def found_as_english() -> bool:
        async with database.session() as session:
            candidates = await ranking.lexical_arm(
                session,
                # Matches only if the vectors were stemmed as English: "ribosomes" is stored as
                # "ribosom" and the query's "ribosome" stems to the same.
                query="ribosome assembling polypeptide",
                configuration="english",
                kinds=(DocumentKind.BOOK,),
                user_id=None,
                document_ids=None,
                limit=10,
            )
        return bool(candidates)

    assert await found_as_english()

    storage.objects[MANIFEST_KEY] = _manifest(
        _record(content_sha256=digest, language="ar", licence_cleared_at=cleared)
    )
    second = await ingestor.run()

    assert second.updated == 1
    assert second.ingested == 0
    assert second.outcomes[0].reason == "language"
    assert not await found_as_english()
    async with database.session() as session:
        counted = await session.execute(
            select(
                CorpusLexemeFrequency.config_name,
                CorpusLexemeFrequency.lexeme,
                CorpusLexemeFrequency.chunk_count,
            )
        )
        carried = await session.execute(
            text(
                "SELECT c.search_config, t.word, count(*) FROM corpus_chunks AS c "
                "JOIN unnest(c.search_vector) AS t(word, positions, weights) ON TRUE "
                "GROUP BY c.search_config, t.word"
            )
        )
        totals = await session.execute(
            select(CorpusLexemeTotal.config_name, CorpusLexemeTotal.chunk_count)
        )
        lexed_as = (await session.execute(select(CorpusChunk.search_config))).scalars().all()
        assert set(lexed_as) == {"arabic"}
        assert sorted(counted.tuples()) == sorted(carried.tuples())
        assert dict(totals.tuples().all()) == {"english": 0, "arabic": len(lexed_as)}


async def test_an_older_pipeline_version_is_re_read_even_when_the_bytes_match(
    database: Database,
) -> None:
    """The byte-digest skip froze every document at whatever the pipeline did the day it was
    read, so a defect fixed later never reached the books it had already damaged. The stamp is
    what lets a fix reach them — once, and deliberately."""
    document = born_digital_pdf(LINES)
    digest = sha256_digest(document)
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record(content_sha256=digest)), "src/uoj-bio-101.pdf": document}
    )
    ingestor = _ingestor(database, storage)
    first = await ingestor.run()
    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
        assert stored is not None
        assert stored.ingestion_version == INGESTION_VERSION
        await session.execute(
            update(CorpusDocument)
            .where(CorpusDocument.id == BOOK_ID)
            .values(ingestion_version=INGESTION_VERSION - 1)
        )

    second = await ingestor.run()
    third = await ingestor.run()

    assert first.ingested == 1
    assert second.ingested == 1  # re-read: the stored reading was an older pipeline's
    assert third.ingested == 0
    assert third.skipped == 1
    async with database.session() as session:
        stored = await session.get(CorpusDocument, BOOK_ID)
    assert stored is not None
    assert stored.ingestion_version == INGESTION_VERSION


# ---------------------------------------------------------------- incremental re-runs ---


async def test_an_unchanged_document_is_skipped_without_being_downloaded(
    database: Database,
) -> None:
    """§10.3's incremental re-run.

    A run that could not tell an unchanged document from a new one would re-OCR the entire
    corpus every time — the largest single item on §18.9's platform-cost register, paid again
    for nothing.
    """
    document = born_digital_pdf(LINES)
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record(content_sha256=sha256_digest(document))),
            "src/uoj-bio-101.pdf": document,
        }
    )
    ingestor = _ingestor(database, storage)

    first = await ingestor.run()
    second = await ingestor.run()

    assert first.ingested == 1
    assert second.ingested == 0
    assert second.skipped == 1
    assert storage.fetched.count("src/uoj-bio-101.pdf") == 1


async def test_a_manifest_with_no_digest_still_only_pays_for_a_document_once(
    database: Database,
) -> None:
    """The manifest's digest saves an object read, not an OCR pass.

    §10.3.4's gate adopted an engine that bills per page, so a textbook the scanning operation
    shipped without a digest used to cost a wasted recognition pass on every re-run and would
    now cost its whole OCR bill again, every time, forever. The run therefore computes the
    digest from the object's own bytes and skips on that.

    Nothing is trusted that was not trusted before — the digest is derived from the file, never
    taken from the manifest — so the safe direction is preserved and only the price of holding
    it changes.
    """
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": born_digital_pdf(LINES)}
    )
    ingestor = _ingestor(database, storage)

    first = await ingestor.run()
    second = await ingestor.run()

    assert first.ingested == 1
    assert second.ingested == 0
    assert second.skipped == 1


async def test_a_changed_file_is_re_ingested_even_when_the_manifest_never_named_a_digest(
    database: Database,
) -> None:
    """The other half of the same rule, and the one that makes it safe.

    Skipping on a computed digest must not freeze a corpus nobody could correct: a textbook
    replaced in place, with a manifest line that says nothing about it either way, is still
    picked up — because the bytes are what is compared.
    """
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": born_digital_pdf(LINES)}
    )
    ingestor = _ingestor(database, storage)
    await ingestor.run()

    storage.objects["src/uoj-bio-101.pdf"] = born_digital_pdf(
        ["Cell Structure, Second Edition", *LINES[1:]]
    )
    second = await ingestor.run()

    assert second.ingested == 1
    assert second.skipped == 0


async def test_changed_content_retires_its_chunks_rather_than_appending(
    database: Database,
) -> None:
    """Appending would leave the superseded text retrievable, and a later answer grounded
    on a paragraph the document no longer contains is exactly what §10.12 exists to prevent
    — verified, and false.

    The first edition's chunks are *retired* rather than deleted
    (`knowledge/lifecycle.py`): `superseded_at` is set and `ranking.eligible()` stops
    returning them, so the second edition is what grounds an answer while a citation
    written against the first edition still resolves. Deleting them is what raised a
    foreign-key violation the moment a student had cited the book (§3.6), and a corpus book
    is citable by everyone."""
    first_edition = born_digital_pdf(LINES)
    second_edition = born_digital_pdf(
        [
            "Cell Structure, Second Edition",
            "The mitochondrion houses the electron transport chain, and the",
            "chemiosmotic gradient it establishes drives ATP synthase directly.",
            "Peroxisomes handle the beta-oxidation of very-long-chain fatty acids.",
        ]
    )
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record(content_sha256=sha256_digest(first_edition))),
            "src/uoj-bio-101.pdf": first_edition,
        }
    )
    ingestor = _ingestor(database, storage)
    await ingestor.run()

    storage.objects["src/uoj-bio-101.pdf"] = second_edition
    storage.objects[MANIFEST_KEY] = _manifest(_record(content_sha256=sha256_digest(second_edition)))
    await ingestor.run()

    async with database.session() as session:
        rows = (
            await session.execute(
                select(CorpusChunk.text, CorpusChunk.superseded_at).where(
                    CorpusChunk.document_id == BOOK_ID
                )
            )
        ).all()

    current = "\n".join(text for text, superseded_at in rows if superseded_at is None)
    retired = "\n".join(text for text, superseded_at in rows if superseded_at is not None)
    assert "Peroxisomes" in current
    assert "Ribosomes assemble polypeptides" not in current
    assert "Ribosomes assemble polypeptides" in retired


# ----------------------------------------------------------------- honest failures ---


async def test_a_missing_object_fails_its_own_entry_only(database: Database) -> None:
    """One book's failure never stops the corpus — the same reasoning
    `external/materialise.py` records for one bad provider record vetoing a rung."""
    other = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000002")
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(
                _record(storage_key="src/missing.pdf"),
                _record(document_id=str(other), storage_key="src/present.pdf"),
            ),
            "src/present.pdf": born_digital_pdf(LINES),
        }
    )

    report = await _ingestor(database, storage).run()

    assert report.ingested == 1
    assert report.failed == 1
    assert {outcome.reason for outcome in report.outcomes if outcome.status == "failed"} == {
        "object_missing"
    }


async def test_a_digest_that_does_not_match_the_file_fails_the_entry(
    database: Database,
) -> None:
    """The manifest's digest is a claim about the file, checked against the file.

    A mismatch means the two are out of step, and ingesting either one would record a corpus
    whose provenance nobody can reconstruct.
    """
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record(content_sha256="0" * 64)),
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES),
        }
    )

    report = await _ingestor(database, storage).run()

    assert report.failed == 1
    assert report.outcomes[0].reason == "digest_mismatch"


async def test_a_file_that_is_not_a_pdf_fails_the_entry(database: Database) -> None:
    """The sniffer still re-validates it, because a manifest is a claim like any other."""
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": b"not a pdf at all"}
    )

    report = await _ingestor(database, storage).run()

    assert report.failed == 1
    assert report.outcomes[0].reason == "type_rejected"


async def test_a_pdf_that_needs_a_password_fails_its_own_entry_as_unsanitisable(
    database: Database,
) -> None:
    """A file that cannot be proven clean is refused rather than passed to a parser, and the
    reason is the code a student-facing path would also use."""
    import io

    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(born_digital_pdf(LINES))))
    writer.encrypt("a user password")
    buffer = io.BytesIO()
    writer.write(buffer)
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": buffer.getvalue()}
    )

    report = await _ingestor(database, storage).run()

    assert report.failed == 1
    assert report.outcomes[0].reason == "not_sanitisable"


async def test_a_pdf_with_nothing_in_it_is_reported_as_having_no_content(
    database: Database,
) -> None:
    """A real document with nothing quotable is a different fact from a parse that failed."""
    from tests.eulen.knowledge.ingestion.conftest import imageless_pdf

    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": imageless_pdf(1)}
    )

    report = await _ingestor(database, storage).run()

    assert report.failed == 1
    assert report.outcomes[0].reason in {"no_content", "parse_failed"}


def test_the_report_summarises_a_run_in_countable_terms() -> None:
    """§10.3.3's triage publishes its own precision and recall, and §18.9 Group C names this
    run's OCR the largest single item on the platform-cost register. A run that reported only
    "done" would make both unmeasurable."""
    from eulen.knowledge.ingestion.batch import BatchReport, DocumentOutcome

    report = BatchReport()
    report.record(
        DocumentOutcome(
            document_id=BOOK_ID, status="ingested", chunks=4, ocr_pages=2, visual_pages=3
        )
    )
    report.record(DocumentOutcome(document_id=BOOK_ID, status="skipped"))
    report.record(DocumentOutcome(document_id=BOOK_ID, status="updated"))
    report.record(DocumentOutcome(document_id=BOOK_ID, status="failed", reason="x"))

    assert report.as_log_fields() == {
        "ingest_documents": 1,
        "ingest_skipped": 1,
        "ingest_updated": 1,
        "ingest_failed": 1,
        "ingest_chunks": 4,
        "ingest_ocr_pages": 2,
        "ingest_visual_pages": 3,
        "ingest_warm_up_failures": 0,
        "ingest_paused": 0,
    }


# ------------------------------------------------------------------- embeddings ---


async def test_chunks_and_pages_are_embedded_and_a_failed_page_is_left_out(
    database: Database,
) -> None:
    """§10.4's text vectors and §33.1 item 5's page vectors, from one run. A page whose
    embedding fails is simply not rankable visually; the document is not failed for it."""
    from dataclasses import replace

    from eulen.knowledge.models import CorpusChunkEmbedding, CorpusPageEmbedding

    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(_record()),
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES, pages=3),
        }
    )
    embedded_pages: list[str | None] = []

    async def embed(texts: Sequence[str]) -> Embedded:
        return Embedded(vectors=tuple([0.1] * 1024 for _ in texts), calls=())

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        embedded_pages.append(text)
        vector = None if len(embedded_pages) == 2 else [0.2] * 2048
        return PageEmbedded(vector=vector, call=None)

    ingestor = replace(
        _ingestor(database, storage),
        embedding_model="text-embedder",
        embed=embed,
        visual_model="visual-embedder",
        embed_page=embed_page,
        visual_concurrency=2,
    )

    report = await ingestor.run()

    assert report.ingested == 1
    assert len(embedded_pages) == 3
    async with database.session() as session:
        chunk_vectors = (await session.execute(select(CorpusChunkEmbedding))).scalars().all()
        page_vectors = (await session.execute(select(CorpusPageEmbedding))).scalars().all()
    assert len(chunk_vectors) == report.chunks
    assert len(page_vectors) == 2


async def test_an_embedder_that_answers_nothing_leaves_the_chunks_lexical(
    database: Database,
) -> None:
    from dataclasses import replace

    from eulen.knowledge.models import CorpusChunkEmbedding

    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": born_digital_pdf(LINES)}
    )

    async def unavailable(texts: Any) -> Embedded:
        return Embedded(vectors=None, calls=())

    ingestor = replace(
        _ingestor(database, storage), embedding_model="text-embedder", embed=unavailable
    )

    report = await ingestor.run()

    assert report.ingested == 1
    async with database.session() as session:
        assert (await session.execute(select(CorpusChunkEmbedding))).scalars().all() == []


class _BrokenStorage(FakeStorage):
    async def get(self, key: str) -> bytes:
        if key == "src/broken.pdf":
            raise RuntimeError("the object store answered something unexpected")
        return await super().get(key)


async def test_an_unexpected_failure_fails_its_own_entry_only(database: Database) -> None:
    other = uuid.uuid4()
    storage = _BrokenStorage(
        {
            MANIFEST_KEY: _manifest(
                _record(document_id=str(other), storage_key="src/broken.pdf"), _record()
            ),
            "src/broken.pdf": b"%PDF-1.7",
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES),
        }
    )

    report = await _ingestor(database, storage).run()

    assert report.ingested == 1
    assert [outcome.reason for outcome in report.outcomes if outcome.status == "failed"] == [
        "unhandled"
    ]


# ----------------------------------------- the parser's models are loaded once (§32.89) ---

SECOND_ID = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000002")


class CountingWarmPipeline(Pipeline):
    """A real pipeline whose `warm_up` counts, and can be made to fail."""

    def __init__(self, *, failures: int = 0) -> None:
        structural = DoclingParser()
        super().__init__(
            parsers={
                IngestionRoute.PAGED: structural,
                IngestionRoute.STRUCTURAL: structural,
                IngestionRoute.SPREADSHEET: SpreadsheetParser(),
                IngestionRoute.TEXT: TextParser(),
                IngestionRoute.CITATION: CitationParser(),
            }
        )
        self.warm_ups = 0
        self._failures = failures

    def warm_up(self) -> None:
        self.warm_ups += 1
        if self.warm_ups <= self._failures:
            raise OSError("huggingface.co is unreachable")
        super().warm_up()


def _warming_ingestor(
    database: Database, storage: FakeStorage, pipeline: CountingWarmPipeline
) -> BookLibraryIngestor:
    return BookLibraryIngestor(
        database=database,
        storage=storage,  # type: ignore[arg-type]
        pipeline=pipeline,
        manifest_key=MANIFEST_KEY,
        english_configuration="english",
        arabic_configuration="arabic",
    )


async def test_an_empty_run_loads_nothing(database: Database) -> None:
    """The batch image's empty run (§10.1.1) must not need the network or 1.3 GB."""
    pipeline = CountingWarmPipeline()

    for storage in (FakeStorage(), FakeStorage({MANIFEST_KEY: b"# nothing yet" + bytes([10])})):
        report = await _warming_ingestor(database, storage, pipeline).run()
        assert report.warm_up_failures == 0

    assert pipeline.warm_ups == 0


async def test_the_models_are_loaded_once_for_a_run_that_reads_documents(
    database: Database,
) -> None:
    storage = FakeStorage(
        {
            MANIFEST_KEY: _manifest(
                _record(),
                _record(document_id=str(SECOND_ID), storage_key="src/second.pdf", title="Second"),
            ),
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES),
            "src/second.pdf": born_digital_pdf(["A second book entirely", *LINES]),
        }
    )
    pipeline = CountingWarmPipeline()

    report = await _warming_ingestor(database, storage, pipeline).run()

    assert report.ingested == 2
    assert pipeline.warm_ups == 1


async def test_a_run_that_only_skips_unchanged_documents_loads_nothing(
    database: Database,
) -> None:
    """By the manifest's digest, and by the computed one when the manifest names none: both
    skips come before the point where the models are worth loading."""
    document = born_digital_pdf(LINES)
    for record in (_record(content_sha256=sha256_digest(document)), _record()):
        storage = FakeStorage({MANIFEST_KEY: _manifest(record), "src/uoj-bio-101.pdf": document})
        await _warming_ingestor(database, storage, CountingWarmPipeline()).run()
        pipeline = CountingWarmPipeline()

        report = await _warming_ingestor(database, storage, pipeline).run()

        assert report.skipped == 1
        assert pipeline.warm_ups == 0


async def test_a_failed_load_is_counted_and_the_document_is_still_ingested(
    database: Database,
) -> None:
    """The document builds the parser itself, as it always did; the warm-up only names the
    failure early."""
    storage = FakeStorage(
        {MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": born_digital_pdf(LINES)}
    )
    pipeline = CountingWarmPipeline(failures=1)

    report = await _warming_ingestor(database, storage, pipeline).run()

    assert report.warm_up_failures == 1
    assert report.ingested == 1
    assert report.as_log_fields()["ingest_warm_up_failures"] == 1


async def test_a_load_that_keeps_failing_is_attempted_a_bounded_number_of_times() -> None:
    """Asked for with every document, a dead network would add a timeout to each of hundreds
    of books. After the bound the run stops asking."""
    pipeline = CountingWarmPipeline(failures=100)
    report = BatchReport()
    warm = WarmUp()

    for _ in range(MAX_WARM_UP_ATTEMPTS + 4):
        await warm.ensure(pipeline, report)

    assert pipeline.warm_ups == MAX_WARM_UP_ATTEMPTS
    assert report.warm_up_failures == MAX_WARM_UP_ATTEMPTS
    assert not warm.warm


async def test_a_load_that_recovers_stops_being_asked_for() -> None:
    pipeline = CountingWarmPipeline(failures=1)
    report = BatchReport()
    warm = WarmUp()

    for _ in range(5):
        await warm.ensure(pipeline, report)

    assert pipeline.warm_ups == 2
    assert report.warm_up_failures == 1
    assert warm.warm


# ------------------------------------- one render, retained while the next batch renders ---


class ReadingOcr:
    """An `OcrEngine` whose readings name the page they came from, and that can be told to fail
    or to stop.

    A double for the *engine*, as `test_pipeline.py`'s `CountingOcr` is: what these tests
    measure is that a page's pixels and its own reading reach retention together (the
    confirmed `visual_text` formulation), not what a recognition model reads. `stop_on_call`
    raises what a cancelled extraction ends in — `ExtractionCancelledError`, the error the
    pipeline raises at the next batch boundary once its caller's event is set — so a test can
    put the cancellation exactly where it wants it in the batch sequence.
    """

    def __init__(
        self,
        *,
        fail_on_call: int | None = None,
        stop_on_call: int | None = None,
    ) -> None:
        self.seen: list[int] = []
        self.calls = 0
        self._fail_on_call = fail_on_call
        self._stop_on_call = stop_on_call

    @property
    def name(self) -> str:
        return "reading"

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        self.calls += 1
        self.seen.extend(image.number for image in images)
        if self._fail_on_call == self.calls:
            raise DocumentParseError("reading", "refused", billed_units=len(images))
        if self._stop_on_call == self.calls:
            raise ExtractionCancelledError("reading", billed_units=len(images))
        return ParsedDocument(
            pages=tuple(
                ParsedPage(
                    number=image.number,
                    blocks=(
                        ParsedBlock(
                            text=f"Reading of page {image.number}.",
                            page=image.number,
                            bbox=Rect(top=0.1, left=0.1, width=0.5, height=0.1),
                            confidence=0.9,
                        ),
                    ),
                    confidence=0.9,
                )
                for image in images
            ),
            engine="reading",
            born_digital=False,
            page_count=len(images),
        )


def _record_renders(
    monkeypatch: pytest.MonkeyPatch,
    recorded: dict[str, list[int]],
    contents: dict[int, bytes],
) -> None:
    """Record every rasterisation with the module that asked for it, and its pixels.

    Both ways a page is rendered are wrapped, because "rendered exactly once" is a statement
    about the whole run: the OCR lane's own call (`pipeline._render`) and the retention
    pass's fallback (`batch._retain_pages`).
    """
    for name, module, function in (
        ("pipeline", apart, "render"),
        ("batch", batch_module, "render_pages"),
    ):
        original = getattr(module, function)

        def counting(
            data: bytes,
            *,
            pages: Sequence[int] | None = None,
            dpi: int = 200,
            _original: Callable[..., tuple[PageImage, ...]] = original,
            _name: str = name,
        ) -> tuple[PageImage, ...]:
            result = _original(data, pages=pages, dpi=dpi)
            recorded.setdefault(_name, []).extend(image.number for image in result)
            contents.update({image.number: image.content for image in result})
            return result

        monkeypatch.setattr(module, function, counting)


async def _stored_pages(database: Database) -> list[CorpusPageImage]:
    async with database.session() as session:
        return list(
            (
                await session.execute(
                    select(CorpusPageImage)
                    .where(CorpusPageImage.document_id == BOOK_ID)
                    .order_by(CorpusPageImage.page)
                )
            ).scalars()
        )


async def test_a_scanned_book_is_rasterised_once_and_retained_from_the_scan(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2's mechanism: the OCR lane's own renders are what retention stores and embeds.

    Before the stream, every scanned page was rasterised twice — once for OCR, once again by
    `_retain_pages`, for the same bytes at the same DPI, at 193.0 ms per page
    (`docs/evaluations/tessera/EVALUATION.md` F2). The render count is the fix: each page rasterised
    exactly once, and stored, addressed and embedded from that single render.
    """
    from dataclasses import replace

    document = scanned_pdf(3)
    storage = FakeStorage({MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": document})
    rendered: dict[str, list[int]] = {}
    contents: dict[int, bytes] = {}
    _record_renders(monkeypatch, rendered, contents)
    readings: list[tuple[int, str | None]] = []

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        # The page the pixels belong to, read from what has actually been rendered: the
        # embedder is handed bytes, and that is the whole point of the handoff.
        number = next(number for number, content in contents.items() if content == image)
        readings.append((number, text))
        return PageEmbedded(vector=[0.5] * 2048, call=None)

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr()),
        visual_model="visual-embedder",
        embed_page=embed_page,
        visual_concurrency=2,
    )

    report = await ingestor.run()

    assert report.ingested == 1
    assert report.visual_pages == 3
    assert rendered["pipeline"] == [1, 2, 3]
    assert rendered.get("batch", []) == []
    assert sorted(readings) == [
        (1, "Reading of page 1."),
        (2, "Reading of page 2."),
        (3, "Reading of page 3."),
    ]
    rows = await _stored_pages(database)
    assert [row.page for row in rows] == [1, 2, 3]
    assert {row.storage_key for row in rows} <= set(storage.written)
    async with database.session() as session:
        vectors = (await session.execute(select(CorpusPageEmbedding))).scalars().all()
    assert sorted(vector.page for vector in vectors) == [1, 2, 3]


async def test_a_born_digital_book_is_rendered_once_by_the_retention_pass(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of the seam: the pages the OCR lane never renders.

    Every page of a born-digital book is parsed, so the OCR lane renders none of them and
    retention renders them itself — once per page, a batch at a time, with the next batch's
    render overlapping this batch's store and embed (`docs/evaluations/tessera/EVALUATION.md` F2,
    E5's harness B: -30.9 % to -46.7 % wall time).
    """
    from dataclasses import replace

    storage = FakeStorage(
        {
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES, pages=3),
            MANIFEST_KEY: _manifest(_record()),
        }
    )
    rendered: dict[str, list[int]] = {}
    _record_renders(monkeypatch, rendered, {})
    embedded: list[str | None] = []

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        embedded.append(text)
        return PageEmbedded(vector=[0.5] * 2048, call=None)

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr()),
        visual_model="visual-embedder",
        embed_page=embed_page,
    )

    report = await ingestor.run()

    assert report.ingested == 1
    assert rendered.get("pipeline", []) == []
    assert rendered["batch"] == [1, 2, 3]
    assert len(embedded) == 3
    assert all(text for text in embedded)
    assert [row.page for row in await _stored_pages(database)] == [1, 2, 3]


async def test_a_stream_that_cannot_keep_up_loses_no_page(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Backpressure has a ceiling, and reaching it is a *performance* event, not a data one.

    With the offer timeout cut to nothing and a consumer that finishes no page before the
    stream has given up on it, the stream stops taking batches part-way through the book — one
    log line — and every page is still stored and embedded, by whichever half of the mechanism
    reached it, and the document still commits. This is the property that makes the stream safe
    to have at all: billed OCR never waits on it, and nothing it fails to deliver is lost.

    The assertions are completeness, not routing: a batch the stream accepted but could not
    keep is delivered late, and `_retain_pages` drains the stream before deciding what is
    missing, so no page is retained twice.
    """
    from dataclasses import replace

    document = scanned_pdf(5)
    storage = FakeStorage({MANIFEST_KEY: _manifest(_record()), "src/uoj-bio-101.pdf": document})
    rendered: dict[str, list[int]] = {}
    _record_renders(monkeypatch, rendered, {})
    monkeypatch.setattr(batch_module, "PAGE_STREAM_OFFER_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(batch_module, "PAGE_STREAM_DEPTH", 1)

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        while "stopped taking batches" not in caplog.text:
            await asyncio.sleep(0.01)
        return PageEmbedded(vector=[0.5] * 2048, call=None)

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr(), ocr_batch_pages=1),
        visual_model="visual-embedder",
        embed_page=embed_page,
    )

    report = await ingestor.run()

    assert report.ingested == 1
    assert report.visual_pages == 5
    assert "stopped taking batches" in caplog.text
    assert rendered["pipeline"] == [1, 2, 3, 4, 5]
    rows = await _stored_pages(database)
    assert [row.page for row in rows] == [1, 2, 3, 4, 5]
    async with database.session() as session:
        vectors = (await session.execute(select(CorpusPageEmbedding))).scalars().all()
    assert sorted(vector.page for vector in vectors) == [1, 2, 3, 4, 5]


async def test_a_page_vector_the_schema_cannot_hold_leaves_the_page_out_not_the_document(
    database: Database,
) -> None:
    """Problem 4's own failure, at the write boundary.

    A page vector the `halfvec(2048)` column cannot hold — a wrong width, a `NaN`, a magnitude
    past 65,504 — used to reach the insert, where pgvector refused it inside the document's own
    transaction: the document's chunks rolled back with it, and the book was failed for a
    page's vector. The page is left out of `corpus_page_embeddings` instead — the degradation
    `VisualPageSource` already handles — and the document lands with its other pages embedded.
    """
    from dataclasses import replace

    storage = FakeStorage(
        {
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES, pages=3),
            MANIFEST_KEY: _manifest(_record()),
        }
    )
    seen: list[int] = []

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        seen.append(len(seen) + 1)
        vector = (
            [70000.0, *[0.0] * (VISUAL_EMBEDDING_DIMENSIONS - 1)]
            if len(seen) == 2
            else [0.5] * VISUAL_EMBEDDING_DIMENSIONS
        )
        return PageEmbedded(vector=vector, call=None)

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr()),
        visual_model="visual-embedder",
        embed_page=embed_page,
    )

    report = await ingestor.run()

    assert report.ingested == 1
    assert report.visual_pages == 2
    async with database.session() as session:
        pages = sorted((await session.execute(select(CorpusPageEmbedding.page))).scalars().all())
        chunks = (await session.execute(select(CorpusChunk))).scalars().all()
    assert pages == [1, 3]
    assert chunks  # the document's chunks are not collateral damage


async def test_a_chunk_vector_the_schema_cannot_hold_leaves_the_document_lexical(
    database: Database,
) -> None:
    """The same check on the other vector column, and the same failure it prevents.

    All or nothing for a document's chunk vectors: half-embedded, its embedded chunks would
    outrank its own unembedded ones on the vector arm for no reason but which batch they fell
    in. The document's chunks are still written — before this check, pgvector refusing one
    vector inside the same transaction rolled the document back entirely.
    """
    from dataclasses import replace

    from eulen.knowledge.models import CorpusChunkEmbedding

    storage = FakeStorage(
        {
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES, pages=2),
            MANIFEST_KEY: _manifest(_record()),
        }
    )

    async def embed(texts: Sequence[str]) -> Embedded:
        broken = [float("nan"), *[0.0] * (EMBEDDING_DIMENSIONS - 1)]
        return Embedded(vectors=tuple(broken for _ in texts), calls=())

    ingestor = replace(_ingestor(database, storage), embedding_model="text-embedder", embed=embed)

    report = await ingestor.run()

    assert report.ingested == 1
    assert report.chunks > 0
    async with database.session() as session:
        assert (await session.execute(select(CorpusChunkEmbedding))).scalars().all() == []
        assert (await session.execute(select(CorpusChunk))).scalars().all() != []


async def test_one_pages_embedder_failing_does_not_lose_the_batchs_other_calls(
    database: Database,
) -> None:
    """A page whose embedder *raises* is a page that failed to embed, not a failed batch.

    The batch's other pages have already been billed and their vectors are the document's, so
    the failure is isolated: the page is left out of `corpus_page_embeddings` — the same
    degradation as one that answered `vector=None` — its page render is still addressed, and
    every call that *did* answer is filed. An accounting that dropped the other two because the
    third raised would understate the register §25.2 reconciles against the vendor's invoices.
    """
    from dataclasses import replace

    storage = FakeStorage(
        {
            "src/uoj-bio-101.pdf": born_digital_pdf(LINES, pages=3),
            MANIFEST_KEY: _manifest(_record()),
        }
    )
    spend = RecordingPageSpend()
    seen: list[int] = []

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        seen.append(len(seen) + 1)
        if len(seen) == 2:
            raise RuntimeError("the route answered nonsense for this page")
        return PageEmbedded(vector=_page_vector(), call=_page_call())

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr()),
        visual_model="visual-embedder",
        embed_page=embed_page,
        metering=spend.as_service(),
    )

    report = await ingestor.run()

    assert report.ingested == 1
    assert report.visual_pages == 2
    assert len(spend.calls) == 2
    async with database.session() as session:
        pages = sorted((await session.execute(select(CorpusPageEmbedding.page))).scalars().all())
        addressed = sorted((await session.execute(select(CorpusPageImage.page))).scalars().all())
    assert pages == [1, 3]
    assert addressed == [1, 2, 3]


async def test_a_page_that_got_no_vector_is_given_one_by_a_later_run(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page without a vector is invisible to the visual ranking, and its book is unchanged: a
    later run embeds that page alone, from the text already stored, with no OCR. An embedder that
    still refuses is asked for one batch and no more, and a finished book is not downloaded."""
    from dataclasses import replace

    document = scanned_pdf(3)
    storage = FakeStorage(
        {
            "src/uoj-bio-101.pdf": document,
            MANIFEST_KEY: _manifest(_record(content_sha256=sha256_digest(document))),
        }
    )
    monkeypatch.setattr(batch_module, "PAGE_BATCH", 1)
    engine = ReadingOcr()
    refusing = True
    asked: list[str | None] = []

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        asked.append(text)
        refused = refusing and text != "Reading of page 1."
        return PageEmbedded(vector=None if refused else _page_vector(), call=None)

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(engine),
        visual_model="visual-embedder",
        embed_page=embed_page,
    )

    first = await ingestor.run()
    asked.clear()
    second = await ingestor.run()

    assert (first.ingested, first.visual_pages) == (1, 1)
    assert (second.skipped, second.visual_pages) == (1, 0)
    assert len(asked) == 1

    refusing = False
    asked.clear()
    third = await ingestor.run()
    fetched = storage.fetched.count("src/uoj-bio-101.pdf")
    fourth = await ingestor.run()

    assert (third.updated, third.visual_pages) == (1, 2)
    assert third.outcomes[0].reason == "pages"
    assert set(asked) == {"Reading of page 2.", "Reading of page 3."}
    assert fourth.skipped == 1
    assert storage.fetched.count("src/uoj-bio-101.pdf") == fetched
    assert engine.calls == 1
    async with database.session() as session:
        ranked = (await session.execute(select(CorpusPageEmbedding.page))).scalars().all()
    assert sorted(ranked) == [1, 2, 3]


@pytest.mark.parametrize("bucket_answers", [True, False])
async def test_a_page_that_can_have_no_vector_holds_back_neither_its_book_nor_the_other_pages(
    database: Database, monkeypatch: pytest.MonkeyPatch, bucket_answers: bool
) -> None:
    """The first page is refused on every run, and a pass ends at a batch without a vector: always
    asked for in page order, the rest of the book would never have theirs. And whatever becomes of
    its pages, a book that is as its manifest says is up to date."""
    from dataclasses import replace

    document = scanned_pdf(3)
    storage = FakeStorage(
        {
            "src/uoj-bio-101.pdf": document,
            MANIFEST_KEY: _manifest(_record(content_sha256=sha256_digest(document))),
        }
    )
    monkeypatch.setattr(batch_module, "PAGE_BATCH", 1)

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        refused = text == "Reading of page 1."
        return PageEmbedded(vector=None if refused else _page_vector(), call=None)

    ingestor = replace(_ingestor(database, storage), pipeline=_pipeline(ReadingOcr()))
    await ingestor.run()
    ingestor = replace(ingestor, visual_model="visual-embedder", embed_page=embed_page)
    fetch = storage.get

    async def get(key: str) -> bytes:
        if key != MANIFEST_KEY and not bucket_answers:
            raise ConnectionError("the bucket does not answer")
        return await fetch(key)

    monkeypatch.setattr(storage, "get", get)
    monkeypatch.setattr("random.sample", lambda pages, _: pages[::-1])
    report = await ingestor.run()

    assert (report.failed, report.visual_pages) == (0, 2 if bucket_answers else 0)
    async with database.session() as session:
        ranked = (await session.execute(select(CorpusPageEmbedding.page))).scalars().all()
    assert sorted(ranked) == ([2, 3] if bucket_answers else [])


async def test_everything_a_book_waits_for_is_done_before_its_transaction_opens() -> None:
    """The transaction that writes a book holds the lock a turn waits for when it keeps a web
    result, so by the time it opens every vector has been answered and every page is stored."""
    from tests.eulen.knowledge.ingestion.test_pipeline_closure import StubPaged

    class OpenedError(Exception):
        """Raised where the transaction would begin."""

    class Opening:
        def session(self) -> None:
            raise OpenedError

    asked: list[str] = []

    async def embed(texts: Sequence[str]) -> Embedded:
        asked.append("chunks")
        return Embedded(vectors=tuple([0.1] * EMBEDDING_DIMENSIONS for _ in texts), calls=())

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        asked.append("page")
        return PageEmbedded(vector=_page_vector(), call=None)

    storage = FakeStorage()
    pipeline = Pipeline(parsers={IngestionRoute.PAGED: StubPaged(2)})
    ingestor = BookLibraryIngestor(
        database=cast("Database", Opening()),
        storage=storage,  # type: ignore[arg-type]
        pipeline=pipeline,
        manifest_key=MANIFEST_KEY,
        english_configuration="english",
        arabic_configuration="arabic",
        embedding_model="text-embedder",
        embed=embed,
        visual_model="visual-embedder",
        embed_page=embed_page,
    )
    document = born_digital_pdf(LINES, pages=2)
    extraction = await asyncio.to_thread(
        pipeline.extract, document, declared_mime="application/pdf", language="en"
    )

    with pytest.raises(OpenedError):
        await ingestor._write(parse_entry(_record()), extraction, digest=sha256_digest(document))

    assert asked == ["chunks", "page", "page"]
    assert _stored_page_objects(storage)


# ------------------------- what a document that does not land leaves behind, and who takes it ---


class _OpenFuse:
    """A spend fuse that is never closed — a run's precondition, not its subject."""

    async def closed(self, account: Any, now: datetime) -> bool:
        return False


class RecordingPageSpend:
    """Remembers the platform calls filed against it, for the ledger's side of a failure.

    A double for `CreditService`, as `test_ocr_page_spend.py`'s `RecordingCredits` is: what is
    asserted here is that a call the provider *answered* is filed even when the document it
    belonged to never landed, because §18.9 charges what was spent and §25.2 reconciles it. The
    fuse is the one part of the service a *run* needs (`_paused`) and it is open throughout.
    """

    def __init__(self) -> None:
        self.calls: list[ModelCall] = []
        self.fuse = _OpenFuse()

    def spend_account(self, owner: Any) -> str:
        return "platform"

    def model_account(self, model: str) -> str:
        return "openrouter"

    async def record_platform_call(
        self, *, purpose: Any, call: ModelCall, at: datetime, activity: Any = None
    ) -> None:
        self.calls.append(call)

    def as_service(self) -> CreditService:
        return cast("CreditService", self)


def _page_vector() -> list[float]:
    return [0.5] * VISUAL_EMBEDDING_DIMENSIONS


def _page_call(*, tokens: int = 800) -> ModelCall:
    return ModelCall(
        purpose=ComputePurpose.EMBEDDING,
        model_requested="visual-embedder",
        model_served="visual-embedder",
        occurred_at=datetime.now(UTC),
        input_tokens=tokens,
    )


async def test_a_failed_extraction_writes_no_row_and_files_its_spend(
    database: Database,
) -> None:
    """The invoice of an extraction that fails after it stored pages.

    Two pages were rendered, stored and embedded by the stream before the engine refused the
    second batch. The write never ran, so no row names them, and the two provider calls that
    *were* answered are in the ledger: the book failed, the spend did not.
    """
    from dataclasses import replace

    storage = FakeStorage(
        {"src/uoj-bio-101.pdf": scanned_pdf(5), MANIFEST_KEY: _manifest(_record())}
    )
    spend = RecordingPageSpend()
    answered: list[int] = []

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        answered.append(1)
        return PageEmbedded(vector=_page_vector(), call=_page_call())

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr(fail_on_call=2), ocr_batch_pages=2),
        visual_model="visual-embedder",
        embed_page=embed_page,
        metering=spend.as_service(),
    )

    report = await ingestor.run()

    assert report.ingested == 0 and report.failed == 1
    assert len(answered) == 2
    assert len(spend.calls) == 2
    async with database.session() as session:
        assert (await session.execute(select(CorpusChunk))).scalars().all() == []
        assert (await session.execute(select(CorpusPageImage))).scalars().all() == []
        assert (await session.execute(select(CorpusPageEmbedding))).scalars().all() == []


async def test_a_cancelled_extraction_finishes_the_batch_in_flight_so_its_call_is_filed(
    database: Database,
) -> None:
    """A cancellation stops the stream, but not the batch it is already paying for.

    The consumer is holding its first batch's provider call when the extraction stops at the
    second batch's boundary and `abandon` runs. Finishing that batch is the accounting half: the
    calls have been made, and the only place their cost is ever stated is the result the batch is
    waiting for. The batch that was merely *queued* costs nothing — nothing was embedded for it —
    and is dropped, so the ledger states exactly two calls for a book that read four pages.
    """
    from dataclasses import replace

    storage = FakeStorage(
        {"src/uoj-bio-101.pdf": scanned_pdf(5), MANIFEST_KEY: _manifest(_record())}
    )
    spend = RecordingPageSpend()
    held = asyncio.Event()
    release = asyncio.Event()

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        if not held.is_set():
            held.set()
            # Bounded, so a stream that never reaches the batch fails the test rather than
            # hanging it: the wait is a shape of the test, not of the code under it.
            await asyncio.wait_for(release.wait(), timeout=30)
        return PageEmbedded(vector=_page_vector(), call=_page_call())

    async def release_when_held() -> None:
        await asyncio.wait_for(held.wait(), timeout=30)
        release.set()

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr(stop_on_call=2), ocr_batch_pages=2),
        visual_model="visual-embedder",
        embed_page=embed_page,
        metering=spend.as_service(),
    )

    releaser = asyncio.create_task(release_when_held())
    report = await ingestor.run()
    await releaser

    assert report.failed == 1
    assert len(spend.calls) == 2  # the batch in flight, not the one that was only queued


async def test_a_cancelled_worker_still_finishes_its_batch(database: Database) -> None:
    """The other cancellation: the worker's own task, cancelled while the stream is mid-batch.

    A cancellation is delivered once, and what follows it is an ordinary unwind — so the same
    cleanup runs: the batch in flight is finished (its calls are filed), and nothing is left
    running with nobody to collect it. This is the shape a runner's own `cancel()` produces.
    """
    from dataclasses import replace

    storage = FakeStorage(
        {"src/uoj-bio-101.pdf": scanned_pdf(5), MANIFEST_KEY: _manifest(_record())}
    )
    spend = RecordingPageSpend()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=30)
        return PageEmbedded(vector=_page_vector(), call=_page_call())

    async def release_when_entered() -> None:
        await asyncio.wait_for(entered.wait(), timeout=30)
        release.set()

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr(), ocr_batch_pages=2),
        visual_model="visual-embedder",
        embed_page=embed_page,
        metering=spend.as_service(),
    )

    before = asyncio.all_tasks()
    running = asyncio.create_task(ingestor.run())
    releaser = asyncio.create_task(release_when_entered())
    await asyncio.wait_for(entered.wait(), timeout=30)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await releaser

    assert set(asyncio.all_tasks()) - before == set()
    assert len(spend.calls) == 2  # the batch that was in flight answered, and was filed


async def test_a_retry_leaves_one_object_per_page_however_the_first_attempt_ended(
    database: Database,
) -> None:
    """A book that failed with pages stored is read again, and stores the same pages again.

    Because a key is the digest of its content, the second run's puts of the two pages the first
    run had already stored are no-ops that return the same key: the bucket ends holding exactly
    one object per page, and every row names one of them.
    """
    from dataclasses import replace

    storage = FakeStorage(
        {"src/uoj-bio-101.pdf": scanned_pdf(5), MANIFEST_KEY: _manifest(_record())}
    )

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        return PageEmbedded(vector=_page_vector(), call=None)

    ingestor = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr(fail_on_call=2), ocr_batch_pages=2),
        visual_model="visual-embedder",
        embed_page=embed_page,
    )

    first = await ingestor.run()
    left_behind = _stored_page_objects(storage)
    writes = len(storage.written)

    second = await replace(ingestor, pipeline=_pipeline(ReadingOcr(), ocr_batch_pages=2)).run()

    assert first.failed == 1
    assert len(left_behind) == 2  # pages 1 and 2, stored before the engine refused the next batch
    assert second.ingested == 1
    assert len(_stored_page_objects(storage)) == 5  # one per page: the two left behind were reused
    assert len(storage.written) == writes + 3  # and only the three new pages were written
    async with database.session() as session:
        rows = list((await session.execute(select(CorpusPageImage))).scalars())
    assert {row.storage_key for row in rows} == _stored_page_objects(storage)


async def test_the_sweep_removes_what_a_failed_run_left_and_keeps_what_rows_name(
    database: Database,
) -> None:
    """What takes a failed book's page objects, against the real rows and the boundary that keeps
    it safe.

    The first document fails between its puts and its rows; a second, unrelated document
    then lands normally, its rows naming its own renders. Past the horizon, the sweep removes
    exactly the two the failed run left — and never one a live row names, which is the property
    that makes deleting from a content-addressed prefix safe at all.
    """
    from dataclasses import replace

    storage = FakeStorage(
        {"src/uoj-bio-101.pdf": scanned_pdf(5), MANIFEST_KEY: _manifest(_record())}
    )

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        return PageEmbedded(vector=_page_vector(), call=None)

    failing = replace(
        _ingestor(database, storage),
        pipeline=_pipeline(ReadingOcr(fail_on_call=2), ocr_batch_pages=2),
        visual_model="visual-embedder",
        embed_page=embed_page,
    )
    assert (await failing.run()).failed == 1
    leftover = _stored_page_objects(storage)
    assert len(leftover) == 2

    other = uuid.UUID("aaaaaaaa-0000-4000-8000-000000000002")
    storage.objects[MANIFEST_KEY] = _manifest(
        _record(document_id=str(other), storage_key="src/other.pdf")
    )
    storage.objects["src/other.pdf"] = born_digital_pdf(LINES, pages=3)
    assert (await _ingestor(database, storage).run()).ingested == 1

    removed = await lifecycle.sweep_orphaned_page_images(
        database,
        storage,  # type: ignore[arg-type]
        older_than_days=14,
        now=datetime.now(UTC) + timedelta(days=15),
    )

    async with database.session() as session:
        named = {
            row.storage_key for row in (await session.execute(select(CorpusPageImage))).scalars()
        }
    assert removed == len(leftover)
    assert _stored_page_objects(storage) == named
    assert leftover.isdisjoint(named)
