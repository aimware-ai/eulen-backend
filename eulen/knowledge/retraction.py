"""Whether stored evidence still stands (§32.40, §32.164), and what is said of a saved paper that
does not (§32.166).

A source leaves out the papers it knows are retracted when it answers (`retrieval.descend`). This
is for what was found before and is used again: a passage an earlier answer cited, or one a
research run has gathered. It is apart from `retrieval` because reading a page's address
(`works.paper_at`) loads the registrants, and every provider would then import every other's.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from itertools import batched
from typing import Final

from sqlalchemy import Text, any_, case, column, func, literal, select, table, union_all
from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.knowledge.external.candidate_ranking import look_up
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore, PapersMet
from eulen.knowledge.external.models import SourceRecord
from eulen.knowledge.external.works import paper_at
from eulen.knowledge.models import CorpusChunk, CorpusDocument
from eulen.knowledge.passages import Passage
from eulen.knowledge.scope import saved_documents
from eulen.knowledge.uploaded_papers import OPENING_PAGES, blocks_of, is_headed

logger = logging.getLogger(__name__)

NOTE_SECONDS: Final = 1.0
"""The most a turn waits to learn whether its passages are of retracted papers (`noted`), and a page
for each query that tells it (`known`)."""

PAPERS_AT_ONCE: Final = 100
"""How many papers one search of the records names. The rows a search reads are bounded
(`credibility.LINKED_ROWS`), and past the bound a flag would be missed."""

_LIBRARY_ITEMS = table(
    "library_items",
    column("id"),
    column("bookmarked_document_id"),
    column("source_document_id"),
    column("source_record_id"),
)
_REFERENCES = table("reference_import_records", column("id"), column("doi"), column("url"))
"""`library_items` and the records of its references, by name rather than by import, as `scope.py`
reads them."""


async def withdrawn(
    database: Database, document_ids: Collection[uuid.UUID], *, user_id: uuid.UUID | None
) -> set[uuid.UUID]:
    """Those of these stored documents that are papers known by now to be retracted (§32.164).

    For evidence that is used again, or that was found by several searches at once: a source
    excludes what is known when it answers, and more may be known since. Read from what is stored
    and from what this process has still to store (`candidate_ranking.look_up`); no provider is
    asked. A document with no `source_name` cannot be checked and is not among them.

    **Nor is a paper `user_id` has saved in their own Library**, which is still used and said to be
    retracted (`noted`, §32.166). `None` is a group, which has no Library.
    """
    if not document_ids:
        return set()
    async with database.session() as session:
        named = await session.execute(
            select(CorpusDocument.id, CorpusDocument.source_name).where(
                CorpusDocument.id.in_(document_ids),
                CorpusDocument.source_name.is_not(None),
                CorpusDocument.id.not_in(saved_documents(user_id)),
            )
        )
        papers = {
            document_id: readings
            for document_id, name in named.tuples()
            if name is not None and (readings := _readings(name))
        }
        if not papers:
            return set()
        met = PapersMet()
        await look_up(session, CredibilityStore(), papers, met=met)
    return met.retracted()


async def retracted(session: AsyncSession, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Those of these stored documents and Library items that are, or are taken from, a paper known
    to be retracted (§32.166).

    A saved search result is known by its document's `source_name`, a kept passage by the document
    it was copied from, a reference by its own DOI or address, and a PDF the student uploaded by a
    DOI and the title on its own pages (`_uploaded`). **Every other is not among them, which says
    nothing about it**: most files name no paper, and a paper may be retracted with nobody having
    told Eulen. No outside service is asked.
    """
    if not ids:
        return set()
    item, own = _LIBRARY_ITEMS.alias("item"), _LIBRARY_ITEMS.alias("own")
    source = union_all(
        select(CorpusDocument.id.label("asked"), CorpusDocument.id.label("document_id")).where(
            CorpusDocument.id.in_(ids)
        ),
        *(
            select(item.c.id, named).where(item.c.id.in_(ids), named.is_not(None))
            for named in (item.c.bookmarked_document_id, item.c.source_document_id)
        ),
    ).subquery()
    found = await session.execute(
        select(
            source.c.asked,
            CorpusDocument.source_name,
            _REFERENCES.c.doi,
            _REFERENCES.c.url,
            CorpusDocument.id,
            CorpusDocument.stated_dois,
        )
        .join(CorpusDocument, CorpusDocument.id == source.c.document_id)
        # A reference's document has the item's own id.
        .outerjoin(own, own.c.id == CorpusDocument.id)
        .outerjoin(_REFERENCES, _REFERENCES.c.id == own.c.source_record_id)
    )
    papers: dict[uuid.UUID, tuple[CredibilitySignals, ...]] = {}
    uploads: dict[uuid.UUID, tuple[uuid.UUID, list[str]]] = {}
    for asked, name, doi, url, document_id, stated in found.tuples():
        if stated:
            uploads[asked] = (document_id, stated)
            continue
        if name is not None:
            readings = _readings(name)
        elif doi is not None:
            readings = (CredibilitySignals(doi=doi),)
        else:
            readings = paper_at(url) if url is not None else ()
        if readings:
            papers[asked] = readings
    told = await _uploaded(session, dict(uploads.values()))
    given = {asked for asked, (document_id, _) in uploads.items() if document_id in told}
    if not papers:
        return given
    met = PapersMet()
    for some in batched(papers.items(), PAPERS_AT_ONCE, strict=False):
        await look_up(session, CredibilityStore(), dict(some), met=met)
    return given | met.known_retracted()


async def _uploaded(
    session: AsyncSession, stated: Mapping[uuid.UUID, Sequence[str]]
) -> set[uuid.UUID]:
    """Those of these uploaded PDFs, each with the DOIs its opening pages print, that are a
    retracted paper (§32.167).

    **A DOI is not enough**: a comment, a review or a reading list prints that of another paper.
    The file is the paper only where the paper's title also stands over its opening pages
    (`uploaded_papers.is_headed`), and where no title is stored nothing is said. The pages are read
    for a file that prints a retracted paper's DOI, and for no other.
    """
    if not stated:
        return set()
    printed = sorted({doi for dois in stated.values() for doi in dois})
    flagged = await session.execute(
        select(SourceRecord.doi, SourceRecord.title).where(
            SourceRecord.doi == any_(literal(printed, ARRAY(Text))),
            SourceRecord.retracted.is_(True),
            SourceRecord.title != "",
        )
    )
    titles = {doi: title for doi, title in flagged.tuples() if doi and title}
    suspected = {
        document_id: [titles[doi] for doi in dois if doi in titles]
        for document_id, dois in stated.items()
        if not titles.keys().isdisjoint(dois)
    }
    if not suspected:
        return set()
    # As the file has it: what a chunk repeats of the one before it is left out.
    text = case(
        (
            CorpusChunk.carried_characters > 0,
            func.substr(CorpusChunk.text, CorpusChunk.carried_characters + 1),
        ),
        else_=func.concat("\n\n", CorpusChunk.text),
    )
    opening = await session.execute(
        select(
            CorpusChunk.document_id,
            func.string_agg(text, aggregate_order_by(literal(""), CorpusChunk.order_index)),
        )
        .where(
            CorpusChunk.document_id.in_(suspected),
            CorpusChunk.superseded_at.is_(None),
            CorpusChunk.page <= OPENING_PAGES,
        )
        .group_by(CorpusChunk.document_id)
    )
    return {
        document_id
        for document_id, pages in opening.tuples()
        if any(is_headed(blocks_of(pages), title) for title in suspected[document_id])
    }


async def known(session: AsyncSession, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """`retracted`, for a page or a save, which must answer whether or not this can be told: none of
    them where a query fails or takes longer than `NOTE_SECONDS`.

    **In the caller's transaction, behind a savepoint.** On a connection of its own, each request
    would hold two from a pool of few, and would not see an item its own transaction has just saved.
    The savepoint is what keeps a failed query from ending the caller's transaction. It is always
    rolled back, because nothing is written and that also puts the caller's settings back.

    **The database keeps the limit.** Cancelling a query from here would close the connection, and
    the caller's work with it. The limit is each query's, of which a hundred papers take two to
    eight; a locked table stops the first.
    """
    if not ids:
        return set()
    attempt = await session.begin_nested()
    try:
        limit = f"{NOTE_SECONDS * 1000:.0f}ms"
        await session.execute(select(func.set_config("statement_timeout", limit, True)))
        return await retracted(session, ids)
    except Exception:
        logger.warning("Whether sources are retracted could not be read", exc_info=True)
        return set()
    finally:
        await attempt.rollback()


async def noted(database: Database, passages: Sequence[Passage]) -> tuple[Passage, ...]:
    """`passages`, those of papers known to be retracted saying so to the model (§32.166).

    Never costs a turn the student's own material: where it cannot be told in time the passages go
    on without the note, and the API still says it of what the answer cites (`retracted`).
    """
    try:
        async with asyncio.timeout(NOTE_SECONDS), database.session() as session:
            known = await retracted(session, {passage.document_id for passage in passages})
    except Exception:
        logger.warning("Whether saved papers are retracted could not be read", exc_info=True)
        return tuple(passages)
    return tuple(
        replace(passage, retracted=True) if passage.document_id in known else passage
        for passage in passages
    )


def _readings(source_name: str) -> tuple[CredibilitySignals, ...]:
    """The papers a stored document's name can mean: one, or for a page those its address can.

    Given as the identifier it is, so that `CredibilitySignals` spells it as retractions are filed:
    a name is kept as its provider wrote it."""
    scheme, _, rest = source_name.partition(":")
    if scheme == "url":
        return paper_at(rest)
    if scheme == "doi":
        return (CredibilitySignals(doi=rest),)
    return (CredibilitySignals(external_ids={scheme: rest.strip()}),)


__all__ = ["known", "noted", "retracted", "withdrawn"]
