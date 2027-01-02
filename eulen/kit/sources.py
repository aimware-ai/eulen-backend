"""An answer's citations, as something a caller can place, link and read.

Eulen ties a quotation to the passage it came from with a number, `"…" [2]`, and verifies every one
before the answer is released (§10.12). In the app each number opens its source. A caller has only
the text, so two things are done for it:

- each resolved marker closes a `Passage` that carries its `Source`, for the protocols to write as
  their own annotations;
- the numbers are spelled out in a list at the end of the text. Neither protocol has an annotation
  for a book, and plenty of clients show none of any kind: a `[2]` that leads nowhere would be a
  promise the answer does not keep.

Nothing here is guessed. An answer whose markers do not line up with its verified rows
(`chat.service.citation_markers`) keeps its text as it is, without annotations or a list.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.copy import LocalisedText
from eulen.accounts.models import Language
from eulen.chat import service
from eulen.chat.attachments import Attachment
from eulen.kit.asks import file_id
from eulen.kit.events import Passage, Source
from eulen.knowledge import citations as citation_rules
from eulen.knowledge.models import CorpusDocument
from eulen.knowledge.text import query_language

_HEADING: Final = LocalisedText(en="Sources", ar="المصادر")
_DOI: Final = "doi:"
_ADDRESS: Final = "url:"
_UNTITLED: Final = LocalisedText(en="A source with no title", ar="مصدر بلا عنوان")
_IDENTIFIER: Final = re.compile(r"(?!doi:|https?:)[a-z][a-z0-9_]*:\S+")
"""What an index calls a work, which stands for the title of one that has none
(`knowledge.external.papers`). It names the index, so a caller is not shown it."""


def titled(title: str, language: Language) -> str:
    """A source's title, as a caller is shown it."""
    return _UNTITLED.resolve(language) if _IDENTIFIER.fullmatch(title) else title


def address(source_name: str | None) -> str | None:
    """Where a reader finds a document, from the identifier it is kept under.

    Only a DOI and a page's own address: any other identifier is an index's, and a link built
    from one would send the reader to that index rather than to the source."""
    if source_name is None:
        return None
    if source_name.startswith(_DOI):
        return f"https://doi.org/{source_name.removeprefix(_DOI)}"
    if source_name.startswith(_ADDRESS):
        return source_name.removeprefix(_ADDRESS)
    return None


async def passages(
    session: AsyncSession,
    *,
    message_id: uuid.UUID,
    content: str,
    kit_key_id: uuid.UUID,
    files: Sequence[uuid.UUID] = (),
) -> tuple[Passage, ...]:
    """`content` in pieces, each closed by the marker its sources belong to, then the list of them.

    Only a file `kit_key_id` brought is given an id. `files` are the request's own files in the
    order they were sent, so that a citation to one can say which it was."""
    cited = (await service.citations_for(session, [message_id])).get(message_id, ())
    resolved = service.citation_markers(content, cited)
    if not resolved:
        return (Passage(content),) if content else ()
    markers = citation_rules.markers(content)
    known = {row.id: row for row in cited}
    documents = {row.document_id for row in cited}
    named = dict(
        (
            await session.execute(
                select(CorpusDocument.id, CorpusDocument.source_name).where(
                    CorpusDocument.id.in_(documents)
                )
            )
        )
        .tuples()
        .all()
    )
    uploaded = dict(
        (
            await session.execute(
                select(Attachment.id, Attachment.filename).where(
                    Attachment.id.in_(documents), Attachment.kit_key_id == kit_key_id
                )
            )
        )
        .tuples()
        .all()
    )
    places = {identifier: place for place, identifier in enumerate(files)}

    language = language_of(content)
    found: list[Passage] = []
    listed: dict[int, Source] = {}
    position = 0
    for marker, ids in zip(markers, (mark.citation_ids for mark in resolved), strict=True):
        sources: list[Source] = []
        for citation, identifier in zip(marker.citations, ids, strict=True):
            row = known[identifier]
            file = uploaded.get(row.document_id)
            source = Source(
                id=str(row.id),
                title=file or titled(row.document_title, language),
                quote=row.quote,
                url=address(named.get(row.document_id)) if file is None else None,
                file_id=file_id(row.document_id) if file is not None else None,
                file=places.get(row.document_id),
                page=row.page,
            )
            sources.append(source)
            listed.setdefault(citation.index, source)
        found.append(
            Passage(content[position : marker.end], tuple(sources), marker.end - marker.start)
        )
        position = marker.end
    found.append(Passage(content[position:] + _list(listed, language)))
    return tuple(found)


def language_of(text: str) -> Language:
    """The language `text` is mostly in, which whatever Eulen adds beside it is written in."""
    return Language(query_language(text, fallback=Language.EN.value))


def _list(listed: Mapping[int, Source], language: Language) -> str:
    lines = [
        f"[{index}] {source.title}" + (f"\n{source.url}" if source.url else "")
        for index, source in sorted(listed.items())
    ]
    return f"\n\n**{_HEADING.resolve(language)}**\n\n" + "\n\n".join(lines)


__all__ = ["address", "language_of", "passages", "titled"]
