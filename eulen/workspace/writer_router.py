"""§26.2's Writer routes (§16.2): the document canvas on every tier, the spreadsheet
and slide sub-editors from Mach up (§10.2 of the blueprint).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep
from eulen.accounts.entitlements import WriterAccess
from eulen.workspace import writer
from eulen.workspace.models import Document, EditorKind, RevisionOrigin
from eulen.workspace.runtime import runtime_of
from eulen.workspace.writer_content import (
    ContentTooLargeError,
    ContentValidationError,
    size_of,
)

router = APIRouter(prefix="/v1", tags=["writer"])


def _require_editor_entitlement(access: WriterAccess, kind: EditorKind) -> None:
    """Idle gets the document canvas only; Mach and Escape unlock all three (§16.2)."""
    if kind is not EditorKind.DOC and access is WriterAccess.DOCUMENT:
        raise errors.not_entitled()


def _expected_version(if_match: str | None) -> int | None:
    """The version an `If-Match` header names, or `None` where the client sent none.

    `If-Match` carries an ETag; this API's ETags are the document's own integer version, sent
    bare or quoted. A header that is not an integer is a client mistake the request model
    cannot catch, so it is refused rather than ignored — silently dropping it would turn the
    concurrency check the client believes it has into one it does not.
    """
    if if_match is None or if_match.strip() in ("", "*"):
        return None
    stripped = if_match.strip().strip('"')
    if not stripped.isdigit():
        raise errors.invalid_scope(f"the If-Match header {if_match!r} is not a document version")
    return int(stripped)


class DocumentResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: EditorKind
    title: str
    content: dict[str, object]
    version: int
    """The optimistic-concurrency version, sent back on the next save as `If-Match`."""
    updated_at: datetime


def _response(document: Document) -> DocumentResponse:
    return DocumentResponse(
        id=document.id,
        kind=document.kind,
        title=document.title,
        content=document.content,
        version=document.version,
        updated_at=document.updated_at,
    )


class DocumentSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: EditorKind
    title: str
    updated_at: datetime


@router.get("/documents", summary="List Writer documents")
async def list_documents(request: Request, principal: PrincipalDep) -> list[DocumentSummary]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        documents = await writer.list_documents(session, principal.user_id)
        session.expunge_all()
    return [
        DocumentSummary(id=doc.id, kind=doc.kind, title=doc.title, updated_at=doc.updated_at)
        for doc in documents
    ]


class CreateDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: EditorKind
    title: str = Field(min_length=1, max_length=300)
    content: dict[str, object]


@router.post("/documents", status_code=status.HTTP_201_CREATED, summary="Create a Writer document")
async def create_document(
    request: Request, principal: PrincipalDep, body: CreateDocumentRequest
) -> DocumentResponse:
    runtime = runtime_of(request)
    _require_editor_entitlement(principal.entitlements.capabilities.writer, body.kind)
    # Checked before validation, so a body that is both oversized and malformed is answered
    # `context_too_large` — the fact the student can act on — rather than the schema error its
    # size happened to produce first.
    if size_of(body.content) > runtime.document_content_max_bytes:
        raise errors.context_too_large()
    try:
        async with runtime.database.session() as session:
            document = await writer.create_document(
                session,
                principal.user_id,
                kind=body.kind,
                title=body.title,
                content=body.content,
                diagram_max_characters=runtime.diagram_max_characters,
                max_content_bytes=runtime.document_content_max_bytes,
            )
            session.expunge_all()
    except ContentTooLargeError as error:
        raise errors.context_too_large() from error
    except (ContentValidationError, writer.CitationVerificationError) as error:
        raise errors.invalid_scope(str(error)) from error
    return _response(document)


@router.get("/documents/{document_id}", summary="One Writer document")
async def read_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> DocumentResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        document = await writer.get_document(session, principal.user_id, document_id)
        session.expunge_all()
    return _response(document)


class UpdateDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=300)
    content: dict[str, object] | None = None


@router.patch("/documents/{document_id}", summary="Edit a Writer document")
async def update_document(
    request: Request,
    principal: PrincipalDep,
    document_id: uuid.UUID,
    body: UpdateDocumentRequest,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> DocumentResponse:
    """The same gates `POST` applies, applied to an edit too: the size bound, which a
    `PATCH` could otherwise walk straight past, and the editor's tier — a spreadsheet or deck
    on an account that has since dropped to Idle is dormant (§10.8), readable and exportable
    but not editable until the student is back on a tier that includes it.

    **`If-Match` is the optimistic-concurrency check** (§16.2): the version read from the
    document's last response, sent back on the save. A version the document has moved past is
    a `409` the client recovers from by reloading, rather than a silent overwrite of whatever
    the other device wrote.
    """
    runtime = runtime_of(request)
    expected_version = _expected_version(if_match)
    if body.content is not None and size_of(body.content) > runtime.document_content_max_bytes:
        raise errors.context_too_large()
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, existing.kind)
            document = await writer.update_document(
                session,
                principal.user_id,
                document_id,
                title=body.title,
                content=body.content,
                origin=RevisionOrigin.USER,
                diagram_max_characters=runtime.diagram_max_characters,
                max_content_bytes=runtime.document_content_max_bytes,
                max_revisions=runtime.document_revision_max_per_document,
                expected_version=expected_version,
            )
            session.expunge_all()
    except writer.VersionConflictError as error:
        raise errors.version_conflict() from error
    except ContentTooLargeError as error:
        raise errors.context_too_large() from error
    except (ContentValidationError, writer.CitationVerificationError) as error:
        raise errors.invalid_scope(str(error)) from error
    return _response(document)


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a Writer document",
)
async def delete_document(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> None:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        await writer.delete_document(session, principal.user_id, document_id)


class RevisionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    origin: RevisionOrigin
    created_at: datetime


@router.get("/documents/{document_id}/revisions", summary="A document's revision history")
async def list_revisions(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID
) -> list[RevisionResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        revisions = await writer.list_revisions(session, principal.user_id, document_id)
        session.expunge_all()
    return [
        RevisionResponse(id=revision.id, origin=revision.origin, created_at=revision.created_at)
        for revision in revisions
    ]


@router.post(
    "/documents/{document_id}/revisions/{revision_id}/revert",
    summary="Revert to an earlier revision",
)
async def revert_document(
    request: Request,
    principal: PrincipalDep,
    document_id: uuid.UUID,
    revision_id: uuid.UUID,
) -> DocumentResponse:
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            existing = await writer.get_document(session, principal.user_id, document_id)
            _require_editor_entitlement(principal.entitlements.capabilities.writer, existing.kind)
            document = await writer.revert_to(
                session,
                principal.user_id,
                document_id,
                revision_id,
                diagram_max_characters=runtime.diagram_max_characters,
                max_revisions=runtime.document_revision_max_per_document,
            )
            session.expunge_all()
    except ContentValidationError as error:
        # A revision stored before a rule it now fails — a diagram written before diagrams
        # were validated — is refused as the edit it would be, never served back unchecked.
        raise errors.invalid_scope(str(error)) from error
    return _response(document)


class RevisionDetail(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    origin: RevisionOrigin
    created_at: datetime
    content: dict[str, object]


@router.get(
    "/documents/{document_id}/revisions/{revision_id}",
    summary="One revision's content",
)
async def read_revision(
    request: Request, principal: PrincipalDep, document_id: uuid.UUID, revision_id: uuid.UUID
) -> RevisionDetail:
    """One revision in full — what a client inspects a state with before reverting to it
    (§16.2), rather than only the id and origin the list gives."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        revision = await writer.get_revision(session, principal.user_id, document_id, revision_id)
        session.expunge_all()
    return RevisionDetail(
        id=revision.id,
        origin=revision.origin,
        created_at=revision.created_at,
        content=revision.content,
    )


class RevisionDiff(BaseModel):
    model_config = ConfigDict(frozen=True)

    diff: str


@router.get(
    "/documents/{document_id}/revisions/{revision_id}/diff",
    summary="A unified diff between two revisions",
)
async def read_revision_diff(
    request: Request,
    principal: PrincipalDep,
    document_id: uuid.UUID,
    revision_id: uuid.UUID,
    against: Annotated[uuid.UUID, Query()],
) -> RevisionDiff:
    """The text that changed between two revisions (§16.2).

    `against` names the revision to compare with — usually the one that preceded
    `revision_id`, but either order works. The same diff answers "what changed in this edit"
    and "what did this revert actually do", because a revert is a revision like any other.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        text = await writer.diff(session, principal.user_id, document_id, revision_id, against)
    return RevisionDiff(diff=text)


__all__ = ["router"]
