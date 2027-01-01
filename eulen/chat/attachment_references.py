"""An attached paper's reference list, as the attachment route reaches it (§16.4, §4.3 B5).

**The contract sits here; the implementation sits in `workspace`.** `GET
/v1/attachments/{id}/references` is `chat`'s route — the attachment is `chat`'s row — but the
reference list and its JSON, BibTeX and RIS renderings are `workspace`'s export capability, and
`chat` sits beneath `workspace`, so it may not import it. This module is the vocabulary the
route asks in — the formats, the list and a `Protocol` for the operations — and imports nothing
from `eulen.workspace` (D3(a)). `workspace.reference_export` speaks it: it takes
all of it from here, beneath it, and its Library route publishes the same three answers.

**The implementation is registered, not imported**, as `chat.agent_reads`' is:
`register_attachment_references` is called once, in `eulen/main.py`'s lifespan, because the
API is the one role that serves the route.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from enum import StrEnum
from typing import Any, Final, Protocol

from fastapi import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession


class ReferenceFormat(StrEnum):
    """How a reference list is returned."""

    JSON = "json"
    BIBTEX = "bibtex"
    RIS = "ris"


BIBTEX_MEDIA_TYPE: Final = "application/x-bibtex"
RIS_MEDIA_TYPE: Final = "application/x-research-info-systems"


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


REFERENCES_ANSWER: Final[dict[int | str, dict[str, Any]]] = {
    200: {
        "model": ReferenceList,
        "description": "The list, in the format asked for.",
        "content": {
            BIBTEX_MEDIA_TYPE: {"schema": {"type": "string"}},
            RIS_MEDIA_TYPE: {"schema": {"type": "string"}},
        },
    }
}
"""What both reference-list routes declare: the handler returns a file for two of the formats, so
FastAPI cannot read the answer off its return type."""


class AttachmentReferences(Protocol):
    """The reference export, as the attachment route uses it."""

    async def stored(
        self, session: AsyncSession, document_id: uuid.UUID
    ) -> list[dict[str, Any]] | None:
        """The references stored for a document, or `None` where none were extracted."""
        ...

    def render(
        self, document_id: uuid.UUID, entries: Sequence[dict[str, Any]], fmt: ReferenceFormat
    ) -> Response | ReferenceList:
        """The stored list in the format asked for."""
        ...


_references: AttachmentReferences | None = None


def register_attachment_references(references: AttachmentReferences | None) -> None:
    """Make `references` the process's reference export. `None` unregisters it."""
    global _references
    _references = references


def attachment_references() -> AttachmentReferences:
    """The process's reference export.

    **There is no unregistered fallback**, for `agent_reads`' reason: a paper whose reference
    list exists answered as though it had none is a wrong answer, not a degraded one, so a
    process that reaches this without registering is a composition bug and says where the
    registration belongs.
    """
    if _references is None:
        raise RuntimeError(
            "The attachment reference export is not registered: eulen/main.py's lifespan "
            "calls register_attachment_references."
        )
    return _references


__all__ = [
    "BIBTEX_MEDIA_TYPE",
    "REFERENCES_ANSWER",
    "RIS_MEDIA_TYPE",
    "AttachmentReferences",
    "ReferenceEntry",
    "ReferenceFormat",
    "ReferenceList",
    "attachment_references",
    "register_attachment_references",
]
