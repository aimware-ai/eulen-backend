"""The passages of a student's own sources that a Writer draft is written from (§16.2).

The student names Library items and Eulen drafts from what they say. The passages are found as a
chat turn scoped to those items finds them: through the student's own rung of retrieval
(`knowledge.retrieval.descend`), with its licence and tenant gates and its ranking.

**The model names a passage by a small number and never by its identifier.** Each is shown under a
stand-in `chunk_id` (`_stand_in`) that is short to copy, and `cited` puts the passage's own back.
So a citation can only be of a passage that was shown.

**A quotation that is not in its passage is taken off, and the sentence stays.** A draft is long
and one misquoted passage should not cost the student the rest of it: the claim is left without a
source, as a chat answer's is (§10.12), and is plainly uncited in the review.

## Model Experience

**Model-visible text:** the block `drafting` puts in a draft's user message (`block`): each passage
under its stand-in `chunk_id`, its document's title and page and its text, inside the markers chat
puts around retrieved material, with any copy of those markers in the text defused. A passage of a
saved paper known to be retracted says so, under `passages.RETRACTED_INSTRUCTION`. The request
says what the block is and how to cite it (`drafting._SOURCES`, `drafting._CITE_SOURCES`).

**Token effect:** measured with `inference/tokens.py`: 17 tokens of markers and about 30 for each
passage beside its text. At most `retrieval_top_k` passages, and none unless the student names a
source. About 130 more where one is of a retracted paper.

**KV cache effect:** none on the shared prefix. The block is in the trailing user message.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Language
from eulen.data.engine import Database
from eulen.knowledge import ranking, retraction, retrieval
from eulen.knowledge import text as text_tools
from eulen.knowledge.models import RETRIEVABLE_KINDS, CorpusChunk, CorpusDocument
from eulen.knowledge.passages import (
    GROUNDING_CLOSE,
    GROUNDING_OPEN,
    RETRACTED_INSTRUCTION,
    RETRACTED_NOTE,
    Passage,
    defang,
)
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.sources import SourceKind, SourceRequest
from eulen.workspace import library

MAX_SOURCES: Final = 10
"""The most Library items one draft may be written from."""


async def documents_of(
    session: AsyncSession, owner_user_id: uuid.UUID, item_ids: Sequence[uuid.UUID]
) -> tuple[uuid.UUID, ...]:
    """The corpus documents behind Library items of this student's, or `not_found`."""
    items = [
        await library.get_item(session, owner_user_id, item_id)
        for item_id in dict.fromkeys(item_ids)
    ]
    return tuple(dict.fromkeys(item.bookmarked_document_id or item.id for item in items))


async def longest(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_ids: Sequence[uuid.UUID],
    *,
    limit: int,
) -> tuple[Passage, ...]:
    """The longest passages of these documents: the most any search of them can return, which is
    what a draft's cost is predicted from before the search is made."""
    return await _read(
        session,
        owner_user_id,
        document_ids,
        func.char_length(CorpusChunk.text).desc(),
        limit=limit,
    )


async def _read(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_ids: Sequence[uuid.UUID],
    *order: Any,
    limit: int,
) -> tuple[Passage, ...]:
    statement = ranking.eligible(
        select(
            CorpusChunk.id,
            CorpusChunk.document_id,
            CorpusChunk.text,
            CorpusChunk.page,
            CorpusDocument.title,
        ),
        kinds=RETRIEVABLE_KINDS,
        user_id=owner_user_id,
        document_ids=document_ids,
    )
    rows = await session.execute(statement.order_by(*order, CorpusChunk.id).limit(limit))
    return tuple(
        Passage(
            chunk_id=row.id,
            document_id=row.document_id,
            document_title=row.title,
            text=row.text,
            disclosure=SourceKind.PERSONAL_MATERIAL.disclosure,
            score=0.0,
            page=row.page,
        )
        for row in rows
    )


async def found(
    database: Database,
    knowledge: KnowledgeRuntime,
    owner_user_id: uuid.UUID,
    document_ids: Sequence[uuid.UUID],
    *,
    query: str,
    embedding: tuple[float, ...] | None,
    language: Language,
    reservation_id: uuid.UUID,
) -> tuple[Passage, ...]:
    """What these documents say that bears on `query`.

    Where nothing ranks, how they open: "write an introduction from these" names the sources and
    nothing to look for in them."""
    grounding = await retrieval.descend(
        knowledge.registry,
        request=SourceRequest(
            query=query,
            language=language.value,
            embedding=embedding,
            wanted=knowledge.top_k,
            deadline_seconds=knowledge.descent_seconds,
            user_id=owner_user_id,
            reservation_id=reservation_id,
            scope=Scope(kind=ScopeKind.LIBRARY_ITEM, ids=tuple(document_ids)),
        ),
        budget=knowledge.budget(),
        eligible=(SourceKind.PERSONAL_MATERIAL,),
        top_k=knowledge.top_k,
    )
    if grounding.passages:
        return grounding.passages
    async with database.session() as session:
        opening = await _read(
            session, owner_user_id, document_ids, CorpusChunk.order_index, limit=knowledge.top_k
        )
    return await retraction.noted(database, opening)


def _stand_in(number: int) -> uuid.UUID:
    """The `chunk_id` a passage is shown under: its number, in the shape the schema asks for."""
    return uuid.UUID(int=number)


def block(passages: Sequence[Passage]) -> str:
    """The passages as the model reads them."""
    shown = []
    for number, passage in enumerate(passages, start=1):
        page = f", p. {passage.page}" if passage.page is not None else ""
        note = f" ({RETRACTED_NOTE})" if passage.retracted else ""
        shown.append(
            f"chunk_id {_stand_in(number)}: {defang(passage.document_title[:200])}{page}{note}\n"
            f"{defang(passage.text)}"
        )
    said = (RETRACTED_INSTRUCTION,) if any(passage.retracted for passage in passages) else ()
    return "\n\n".join((GROUNDING_OPEN, *said, *shown, GROUNDING_CLOSE))


def cited(content: Any, passages: Sequence[Passage]) -> Any:
    """`content` with each citation of a shown passage naming that passage, and one that quotes
    what its passage does not say removed. Citations the document already had are left as they
    are."""
    if isinstance(content, list):
        return [cited(item, passages) for item in content]
    if not isinstance(content, dict):
        return content
    result = {key: cited(value, passages) for key, value in content.items() if key != "citation"}
    if "citation" in content:
        result["citation"] = _named(content["citation"], passages)
    return result


def _named(citation: Any, passages: Sequence[Passage]) -> Any:
    if citation is None:
        return None
    number = uuid.UUID(str(citation["chunk_id"])).int
    if number >> 64:
        return citation  # a real identifier: one the document already cited
    if not 1 <= number <= len(passages):
        return None
    passage = passages[number - 1]
    if text_tools.contains(passage.text, citation["quote"]) < 0:
        return None
    return {**citation, "chunk_id": str(passage.chunk_id), "page": passage.page}


__all__ = ["MAX_SOURCES", "block", "cited", "documents_of", "found", "longest"]
