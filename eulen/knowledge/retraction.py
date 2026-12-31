"""Whether stored evidence still stands (§32.40, §32.164), and what is said of a saved paper that
does not (§32.165).

A source leaves out the papers it knows are retracted when it answers (`retrieval.descend`). This
is for what was found before and is used again: a passage an earlier answer cited, or one a
research run has gathered. It is apart from `retrieval` because reading a page's address
(`works.paper_at`) loads the registrants, and every provider would then import every other's.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Collection, Sequence
from dataclasses import replace
from typing import Final

from sqlalchemy import column, select, table, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.knowledge.external.candidate_ranking import look_up
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore, PapersMet
from eulen.knowledge.external.works import paper_at
from eulen.knowledge.models import CorpusDocument
from eulen.knowledge.passages import Passage

logger = logging.getLogger(__name__)

NOTE_SECONDS: Final = 1.0
"""The most a turn waits to learn whether its passages are of retracted papers (`noted`)."""

_LIBRARY_ITEMS = table(
    "library_items",
    column("id"),
    column("user_id"),
    column("deleted_at"),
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
    retracted (`noted`, §32.165). `None` is a group, which has no Library.
    """
    if not document_ids:
        return set()
    saved = select(_LIBRARY_ITEMS.c.bookmarked_document_id).where(
        _LIBRARY_ITEMS.c.bookmarked_document_id == CorpusDocument.id,
        _LIBRARY_ITEMS.c.user_id == user_id,
        _LIBRARY_ITEMS.c.deleted_at.is_(None),
    )
    async with database.session() as session:
        named = await session.execute(
            select(CorpusDocument.id, CorpusDocument.source_name).where(
                CorpusDocument.id.in_(document_ids),
                CorpusDocument.source_name.is_not(None),
                ~saved.exists(),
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
    to be retracted (§32.165).

    A saved search result is known by its document's `source_name`, a kept passage by the document
    it was copied from, and a reference by its own DOI or address. **Every other is not among
    them, which says nothing about it**: an uploaded file has no identifier to ask about, and a
    paper may be retracted with nobody having told Eulen.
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
        select(source.c.asked, CorpusDocument.source_name, _REFERENCES.c.doi, _REFERENCES.c.url)
        .join(CorpusDocument, CorpusDocument.id == source.c.document_id)
        # A reference's document has the item's own id.
        .outerjoin(own, own.c.id == CorpusDocument.id)
        .outerjoin(_REFERENCES, _REFERENCES.c.id == own.c.source_record_id)
    )
    papers: dict[uuid.UUID, tuple[CredibilitySignals, ...]] = {}
    for asked, name, doi, url in found.tuples():
        if name is not None:
            readings = _readings(name)
        elif doi is not None:
            readings = (CredibilitySignals(doi=doi),)
        else:
            readings = paper_at(url) if url is not None else ()
        if readings:
            papers[asked] = readings
    if not papers:
        return set()
    met = PapersMet()
    await look_up(session, CredibilityStore(), papers, met=met)
    return met.known_retracted()


async def noted(database: Database, passages: Sequence[Passage]) -> tuple[Passage, ...]:
    """`passages`, those of papers known to be retracted saying so to the model (§32.165).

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


__all__ = ["noted", "retracted", "withdrawn"]
