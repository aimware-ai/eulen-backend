"""Whether stored evidence still stands (§32.40, §32.164).

A source leaves out the papers it knows are retracted when it answers (`retrieval.descend`). This
is for what was found before and is used again: a passage an earlier answer cited, or one a
research run has gathered. It is apart from `retrieval` because reading a page's address
(`works.paper_at`) loads the registrants, and every provider would then import every other's.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import column, select, table

from eulen.data.engine import Database
from eulen.knowledge.external.candidate_ranking import look_up
from eulen.knowledge.external.credibility import CredibilitySignals, CredibilityStore, PapersMet
from eulen.knowledge.external.works import paper_at
from eulen.knowledge.models import CorpusDocument

_LIBRARY_ITEMS = table(
    "library_items", column("user_id"), column("deleted_at"), column("bookmarked_document_id")
)
"""`library_items`, by name rather than by import, as `scope.py` reads it."""


async def withdrawn(
    database: Database, document_ids: Collection[uuid.UUID], *, user_id: uuid.UUID | None
) -> set[uuid.UUID]:
    """Those of these stored documents that are papers known by now to be retracted (§32.164).

    For evidence that is used again, or that was found by several searches at once: a source
    excludes what is known when it answers, and more may be known since. Read from what is stored
    and from what this process has still to store (`candidate_ranking.look_up`); no provider is
    asked. A document with no `source_name` cannot be checked and is not among them.

    **Nor is a paper `user_id` has saved in their own Library.** What becomes of one that is
    retracted is not decided, so it is served as it was. `None` is a group, which has no Library.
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
    await look_up(database, CredibilityStore(), papers, met=met)
    return met.retracted()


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


__all__ = ["withdrawn"]
