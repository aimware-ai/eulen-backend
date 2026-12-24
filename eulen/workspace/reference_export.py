"""The reference list a scholarly PDF carried, as a student takes it away (§16.1, §16.4, §32.13).

**The other half of the Grobid lane.** Ingestion hands a paper's PDF to Grobid and stores what
it read (`corpus_document_references`); this is where a student gets it back, as the BibTeX or
RIS their reference manager reads — the round trip `EULEN_UX_BLUEPRINT.md` §13.1 commits to. The
extraction used to be counted in a log line and dropped, which made the service call a cost with
nothing to show for it.

**Nothing is invented to fill a field** (the rule `bibliography.py` states for every export). A
reference Grobid parsed imperfectly keeps its `raw` text as the title rather than gaining an
author or a year it did not have, and an entry with nothing identifying in it was never stored.

Shared by the two doors a scholarly PDF comes through — a chat attachment and a Library upload —
because they ingest it identically and so export it identically. The Library route imports it;
`chat`'s attachment route cannot, being beneath `workspace`, so it asks through the port it
declares (`chat.attachment_references`), whose `ReferenceFormat` this module speaks and which
`StoredReferences` fills (§4.3 B5, D3(a)).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from fastapi import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.chat.attachment_references import ReferenceFormat
from eulen.knowledge.models import CorpusDocumentReferences
from eulen.workspace import bibliography
from eulen.workspace.reference_manager.entries import canonical_type
from eulen.workspace.reference_manager.file_import import bibtex_name

BIBTEX_MEDIA_TYPE = "application/x-bibtex"
RIS_MEDIA_TYPE = "application/x-research-info-systems"


class ReferenceEntry(BaseModel):
    """One entry, as Grobid read it."""

    model_config = ConfigDict(frozen=True)

    title: str
    authors: tuple[str, ...]
    year: str
    journal: str
    doi: str
    raw: str
    """The entry as the paper printed it. Kept because a parse is imperfect and the printed
    form is what a student can check it against."""


class ReferenceList(BaseModel):
    model_config = ConfigDict(frozen=True)

    references: tuple[ReferenceEntry, ...]


async def stored_references(
    session: AsyncSession, document_id: uuid.UUID
) -> list[dict[str, Any]] | None:
    """The references stored for a document, or `None` where none were extracted — which is a
    paper Grobid could not read, a deployment with no Grobid, or a document that is not a
    paper. The caller answers all three the same way: there is no bibliography to export."""
    row = await session.get(CorpusDocumentReferences, document_id)
    return None if row is None else list(row.entries)


def _citable(document_id: uuid.UUID, index: int, entry: dict[str, Any]) -> bibliography.Citable:
    title = str(entry.get("title") or "").strip() or str(entry.get("raw") or "").strip()
    year = str(entry.get("year") or "").strip()
    return bibliography.Citable(
        key=bibliography.key_for(f"{index:04d}{document_id.hex}", title),
        title=title or "Untitled reference",
        # Grobid gives a name as the paper prints it, given names first, as BibTeX takes one.
        authors=tuple(bibtex_name(str(author)) for author in entry.get("authors") or ()),
        year=int(year) if year.isdecimal() else None,
        venue=str(entry.get("journal") or "").strip() or None,
        doi=str(entry.get("doi") or "").strip() or None,
        item_type=canonical_type("journalArticle" if entry.get("journal") else None).value,
    )


def render(
    document_id: uuid.UUID, entries: Sequence[dict[str, Any]], fmt: ReferenceFormat
) -> Response | ReferenceList:
    """The stored list in the format asked for."""
    if fmt is ReferenceFormat.JSON:
        return ReferenceList(
            references=tuple(
                ReferenceEntry(
                    title=str(entry.get("title") or ""),
                    authors=tuple(str(author) for author in entry.get("authors") or ()),
                    year=str(entry.get("year") or ""),
                    journal=str(entry.get("journal") or ""),
                    doi=str(entry.get("doi") or ""),
                    raw=str(entry.get("raw") or ""),
                )
                for entry in entries
            )
        )
    citables = tuple(_citable(document_id, index, entry) for index, entry in enumerate(entries))
    if fmt is ReferenceFormat.BIBTEX:
        return Response(
            bibliography.bibliography_bibtex(citables),
            media_type=BIBTEX_MEDIA_TYPE,
            headers={"Content-Disposition": 'attachment; filename="references.bib"'},
        )
    return Response(
        bibliography.bibliography_ris(citables),
        media_type=RIS_MEDIA_TYPE,
        headers={"Content-Disposition": 'attachment; filename="references.ris"'},
    )


class StoredReferences:
    """`chat.attachment_references.AttachmentReferences`, as `workspace` fills it: this module's
    two operations, registered by `eulen/main.py` for the attachment route."""

    async def stored(
        self, session: AsyncSession, document_id: uuid.UUID
    ) -> list[dict[str, Any]] | None:
        return await stored_references(session, document_id)

    def render(
        self, document_id: uuid.UUID, entries: Sequence[dict[str, Any]], fmt: ReferenceFormat
    ) -> Response | ReferenceList:
        return render(document_id, entries, fmt)


__all__ = [
    "BIBTEX_MEDIA_TYPE",
    "RIS_MEDIA_TYPE",
    "ReferenceEntry",
    "ReferenceFormat",
    "ReferenceList",
    "StoredReferences",
    "render",
    "stored_references",
]
